from __future__ import annotations

from pathlib import Path

from django.db import transaction
from django.utils import timezone

from jobs.models import JobLog, JobRun
from jobs.services import log_step
from journal_links.models import ClassSheetLink
from pipeline.audit import log_criterion_event
from pipeline.models import CriterionEntry, ValidCriterionTemplate, normalize_criterion_name
from pipeline.services import (
    CriterionNormalizationError,
    WorkbookReadError,
    evaluate_criterion_text_with_ai,
    extract_raw_criteria_from_workbook,
)
from pipeline.services_download import run_download_descriptors_step


def _collect_links(link_id: int | None, class_code: str | None, all_active: bool) -> list[ClassSheetLink]:
    queryset = ClassSheetLink.objects.filter(is_active=True)

    if link_id is not None:
        queryset = queryset.filter(id=link_id)
    elif class_code:
        queryset = queryset.filter(class_code=class_code)
    elif all_active:
        queryset = queryset
    else:
        queryset = ClassSheetLink.objects.none()

    return list(queryset.order_by("id"))


def run_build_criteria_job(
    *,
    link_id: int | None = None,
    class_code: str | None = None,
    all_active: bool = False,
    initiated_by=None,
) -> JobRun:
    links = _collect_links(link_id=link_id, class_code=class_code, all_active=all_active)
    params = {
        "link_id": link_id,
        "class_code": class_code,
        "all_active": all_active,
    }

    job_run = JobRun.objects.create(
        job_type="build_criteria_table",
        status=JobRun.Status.RUNNING,
        started_at=timezone.now(),
        params_json=params,
        initiated_by=initiated_by,
    )

    log_step(
        job_run=job_run,
        level=JobLog.Level.INFO,
        message="Criteria table build started",
        context={"links_count": len(links), **params},
    )

    total_criteria = 0
    ai_ok = 0
    ai_failed = 0
    updated_rows = 0
    rows_failed = 0
    total_sheets_keys: set[tuple[str, str]] = set()
    tables_failed = 0

    try:
        active_valid_templates = set(
            ValidCriterionTemplate.objects.filter(is_active=True).values_list("normalized_name", flat=True)
        )
        download_result = run_download_descriptors_step(links=links, job_run=job_run)
        downloaded = {
            item["link_id"]: item
            for item in download_result.get("files", [])
            if item.get("status") == "success"
        }
        tables_failed += download_result.get("downloads_failed", 0)

        for link in links:
            downloaded_item = downloaded.get(link.id)
            if not downloaded_item:
                continue

            temp_file = Path(downloaded_item["path"])
            try:
                log_step(
                    job_run=job_run,
                    level=JobLog.Level.INFO,
                    message="Start processing table",
                    context={"link_id": link.id, "class_code": link.class_code, "subject": link.subject_name},
                )

                rows = extract_raw_criteria_from_workbook(str(temp_file), class_code=link.class_code)
                total_criteria += len(rows)

                # One transaction per row, and OpenAI outside it: each verdict is paid for, so a
                # failing save of one row must not roll back the others, and no transaction is
                # held open across network calls.
                for row in rows:
                    total_sheets_keys.add((row["source_workbook"], row["source_sheet_name"]))

                    criterion_text_ai = ""
                    validation_status = CriterionEntry.ValidationStatus.PENDING
                    ai_verdict = ""
                    ai_why = ""
                    ai_fix_suggestion = ""
                    ai_variants_json = []
                    needs_recheck = False
                    last_checked_at = None
                    normalized_name = normalize_criterion_name(row["criterion_text"])
                    if normalized_name in active_valid_templates:
                        criterion_text_ai = row["criterion_text"]
                        validation_status = CriterionEntry.ValidationStatus.OVERRIDE
                        ai_verdict = "override"
                        ai_why = "Validated by whitelist template."
                        last_checked_at = timezone.now()
                        log_step(
                            job_run=job_run,
                            level=JobLog.Level.INFO,
                            message="Criterion validated by whitelist",
                            context={
                                "reason": "whitelist",
                                "class_code": row["class_code"],
                                "subject_name": row["subject_name"],
                                "module_number": row["module_number"],
                                "criterion_text": row["criterion_text"],
                            },
                        )
                    else:
                        try:
                            ai_result = evaluate_criterion_text_with_ai(row["criterion_text"])
                            ai_variants_json = ai_result.get("variants", [])
                            criterion_text_ai = ai_variants_json[0] if ai_variants_json else ""
                            ai_verdict = ai_result.get("verdict", "")
                            ai_why = ai_result.get("why", "")
                            ai_fix_suggestion = ai_result.get("fix", "")
                            if criterion_text_ai:
                                ai_ok += 1
                                validation_status = CriterionEntry.ValidationStatus.VALID
                                if not ai_verdict:
                                    ai_verdict = "valid"
                                last_checked_at = timezone.now()
                            else:
                                validation_status = CriterionEntry.ValidationStatus.INVALID
                                if not ai_verdict:
                                    ai_verdict = "invalid"
                                if not ai_why:
                                    ai_why = "AI returned an empty normalization result."
                                if not ai_fix_suggestion:
                                    ai_fix_suggestion = "Уточните формулировку критерия и запустите проверку повторно."
                                needs_recheck = True
                                last_checked_at = timezone.now()
                        except CriterionNormalizationError:
                            ai_failed += 1
                            validation_status = CriterionEntry.ValidationStatus.INVALID
                            ai_verdict = "failed"
                            ai_why = "AI response format is invalid or request failed."
                            ai_fix_suggestion = "Проверьте критерий вручную и запустите recheck."
                            needs_recheck = True
                            last_checked_at = timezone.now()

                    try:
                        with transaction.atomic():
                            entry, _created = CriterionEntry.objects.update_or_create(
                                class_code=row["class_code"],
                                subject_name=row["subject_name"],
                                module_number=row["module_number"],
                                criterion_text=row["criterion_text"],
                                defaults={
                                    "teacher_name": row["teacher_name"],
                                    "criterion_text_ai": criterion_text_ai,
                                    "validation_status": validation_status,
                                    "ai_verdict": ai_verdict,
                                    "ai_why": ai_why,
                                    "ai_fix_suggestion": ai_fix_suggestion,
                                    "ai_variants_json": ai_variants_json,
                                    "needs_recheck": needs_recheck,
                                    "last_checked_at": last_checked_at,
                                    "source_sheet_name": row["source_sheet_name"],
                                    "source_workbook": row["source_workbook"],
                                },
                            )
                            log_criterion_event(
                                entry,
                                event_type="ai_verdict",
                                actor_name="AI Validator",
                                actor_role="system",
                                reason=ai_why,
                                payload={
                                    "ai_verdict": ai_verdict,
                                    "validation_status": validation_status,
                                    "needs_recheck": needs_recheck,
                                    "job_run_id": str(job_run.id),
                                },
                            )
                    except Exception as exc:  # noqa: BLE001 - one row's failure is that row's
                        rows_failed += 1
                        log_step(
                            job_run=job_run,
                            level=JobLog.Level.ERROR,
                            message=f"Criterion could not be saved: {exc}",
                            context={
                                "class_code": row["class_code"],
                                "subject_name": row["subject_name"],
                                "module_number": row["module_number"],
                                "criterion_text": row["criterion_text"],
                            },
                        )
                        continue
                    updated_rows += 1

                log_step(
                    job_run=job_run,
                    level=JobLog.Level.INFO,
                    message="Table processed",
                    context={
                        "link_id": link.id,
                        "class_code": link.class_code,
                        "criteria_count": len(rows),
                    },
                )
            except WorkbookReadError as exc:
                tables_failed += 1
                log_step(
                    job_run=job_run,
                    level=JobLog.Level.ERROR,
                    message=f"Workbook read failed: {exc}",
                    context={"link_id": link.id, "class_code": link.class_code},
                )
            except Exception as exc:
                tables_failed += 1
                log_step(
                    job_run=job_run,
                    level=JobLog.Level.ERROR,
                    message=f"Table processing failed: {exc}",
                    context={"link_id": link.id, "class_code": link.class_code},
                )
            finally:
                if temp_file.exists():
                    temp_file.unlink(missing_ok=True)

        summary = {
            "total_sheets": len(total_sheets_keys),
            "total_criteria": total_criteria,
            "ai_ok": ai_ok,
            "ai_failed": ai_failed,
            "downloads_total": download_result.get("downloads_total", 0),
            "downloads_success": download_result.get("downloads_success", 0),
            "downloads_failed": download_result.get("downloads_failed", 0),
        }

        if not links or (total_criteria == 0 and tables_failed > 0):
            final_status = JobRun.Status.FAILED
        elif tables_failed > 0 or ai_failed > 0 or rows_failed > 0:
            final_status = JobRun.Status.PARTIAL
        else:
            final_status = JobRun.Status.SUCCESS

        job_run.result_json = {
            "summary": summary,
            "links_total": len(links),
            "links_failed": tables_failed,
            "rows_upserted": updated_rows,
            "rows_failed": rows_failed,
            "downloads": download_result,
        }
        job_run.status = final_status
        job_run.finished_at = timezone.now()
        job_run.save(update_fields=["result_json", "status", "finished_at"])

        log_step(
            job_run=job_run,
            level=JobLog.Level.INFO,
            message="Criteria table build finished",
            context={"status": final_status, "summary": summary},
        )
    except Exception as exc:
        job_run.status = JobRun.Status.FAILED
        job_run.finished_at = timezone.now()
        job_run.save(update_fields=["status", "finished_at"])
        log_step(job_run=job_run, level=JobLog.Level.ERROR, message=f"Build failed: {exc}")

    return job_run