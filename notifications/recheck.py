from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from jobs.models import JobLog, JobRun
from jobs.services import create_pending, log_step, start_run
from jobs.tasks import queue_job
from pipeline.audit import log_criterion_event
from pipeline.models import CriterionEntry, ValidCriterionTemplate, normalize_criterion_name
from pipeline.services import CriterionNormalizationError, evaluate_criterion_text_with_ai

from .services import TelegramSendError, send_telegram


def _log(job_run: JobRun, level: str, message: str, context: dict | None = None) -> None:
    log_step(job_run=job_run, level=level, message=message, context=context)


def _select_entries_for_teacher(teacher_name: str) -> list[CriterionEntry]:
    return list(
        CriterionEntry.objects.filter(
            teacher_name=teacher_name,
            needs_recheck=True,
            validation_status__in=(
                CriterionEntry.ValidationStatus.INVALID,
                CriterionEntry.ValidationStatus.RECHECK,
            ),
        ).order_by("class_code", "subject_name", "module_number", "criterion_text")
    )


def _apply_whitelist_if_matches(entry: CriterionEntry, active_templates: set[str]) -> bool:
    normalized_name = normalize_criterion_name(entry.criterion_text)
    if normalized_name not in active_templates:
        return False

    now = timezone.now()
    entry.criterion_text_ai = entry.criterion_text
    entry.validation_status = CriterionEntry.ValidationStatus.OVERRIDE
    entry.ai_verdict = "override"
    entry.ai_why = "Validated by whitelist template during teacher recheck."
    entry.ai_fix_suggestion = ""
    entry.ai_variants_json = [entry.criterion_text]
    entry.needs_recheck = False
    entry.last_checked_at = now
    entry.save(
        update_fields=[
            "criterion_text_ai",
            "validation_status",
            "ai_verdict",
            "ai_why",
            "ai_fix_suggestion",
            "ai_variants_json",
            "needs_recheck",
            "last_checked_at",
            "updated_at",
        ]
    )
    log_criterion_event(
        entry,
        event_type="recheck",
        actor_name="AI Recheck",
        actor_role="system",
        reason="Validated by whitelist template during teacher recheck.",
        payload={"result": "override"},
    )
    return True


def run_teacher_recheck_for_job(job_run: JobRun, *, teacher_name: str) -> dict:
    entries = _select_entries_for_teacher(teacher_name)
    if not entries:
        summary = {
            "teacher": teacher_name,
            "checked": 0,
            "became_valid": 0,
            "still_invalid": 0,
            "failed": 0,
        }
        _log(job_run, JobLog.Level.INFO, "Teacher recheck skipped: no matching criteria", summary)
        return summary

    active_templates = set(
        ValidCriterionTemplate.objects.filter(is_active=True).values_list("normalized_name", flat=True)
    )

    became_valid = 0
    still_invalid = 0
    failed = 0

    for entry in entries:
        if _apply_whitelist_if_matches(entry, active_templates):
            became_valid += 1
            continue

        try:
            ai_result = evaluate_criterion_text_with_ai(entry.criterion_text)
            verdict = str(ai_result.get("verdict", "")).strip().lower()
            ai_variants = ai_result.get("variants") or []
            ai_text = str(ai_variants[0]).strip() if ai_variants else ""

            entry.criterion_text_ai = ai_text
            entry.ai_verdict = verdict
            entry.ai_why = str(ai_result.get("why", "")).strip()
            entry.ai_fix_suggestion = str(ai_result.get("fix", "")).strip()
            entry.ai_variants_json = ai_variants
            entry.last_checked_at = timezone.now()

            if verdict == "valid":
                entry.validation_status = CriterionEntry.ValidationStatus.VALID
                entry.needs_recheck = False
                became_valid += 1
            elif verdict == "partial":
                entry.validation_status = CriterionEntry.ValidationStatus.RECHECK
                entry.needs_recheck = True
                still_invalid += 1
            else:
                entry.validation_status = CriterionEntry.ValidationStatus.INVALID
                entry.needs_recheck = True
                still_invalid += 1

            entry.save(
                update_fields=[
                    "criterion_text_ai",
                    "validation_status",
                    "ai_verdict",
                    "ai_why",
                    "ai_fix_suggestion",
                    "ai_variants_json",
                    "needs_recheck",
                    "last_checked_at",
                    "updated_at",
                ]
            )
            log_criterion_event(
                entry,
                event_type="recheck",
                actor_name="AI Recheck",
                actor_role="system",
                reason=entry.ai_why,
                payload={
                    "ai_verdict": entry.ai_verdict,
                    "validation_status": entry.validation_status,
                    "needs_recheck": entry.needs_recheck,
                    "job_run_id": str(job_run.id),
                },
            )
        except CriterionNormalizationError:
            failed += 1
            entry.validation_status = CriterionEntry.ValidationStatus.RECHECK
            entry.ai_verdict = "failed"
            entry.ai_why = "AI response format is invalid or request failed during teacher recheck."
            entry.ai_fix_suggestion = "Проверьте критерий вручную и отправьте подтверждение снова."
            entry.needs_recheck = True
            entry.last_checked_at = timezone.now()
            entry.save(
                update_fields=[
                    "validation_status",
                    "ai_verdict",
                    "ai_why",
                    "ai_fix_suggestion",
                    "needs_recheck",
                    "last_checked_at",
                    "updated_at",
                ]
            )
            log_criterion_event(
                entry,
                event_type="recheck",
                actor_name="AI Recheck",
                actor_role="system",
                reason=entry.ai_why,
                payload={
                    "ai_verdict": entry.ai_verdict,
                    "validation_status": entry.validation_status,
                    "needs_recheck": entry.needs_recheck,
                    "job_run_id": str(job_run.id),
                },
            )

    summary = {
        "teacher": teacher_name,
        "checked": len(entries),
        "became_valid": became_valid,
        "still_invalid": still_invalid,
        "failed": failed,
    }
    _log(job_run, JobLog.Level.INFO, "Teacher recheck finished", summary)
    return summary


RECHECK_JOB_TYPE = "teacher_criteria_recheck"
RECHECK_STALE_AFTER_MINUTES = 30


def run_teacher_recheck_job(
    *, source_job_run: JobRun, teacher_name: str, initiated_by=None, job_run: JobRun | None = None
) -> JobRun:
    queued = (job_run.params_json or {}) if job_run is not None else {}
    recheck_job = start_run(
        job_run,
        job_type=RECHECK_JOB_TYPE,
        params={
            "source_job_run_id": str(source_job_run.id),
            "teacher_name": teacher_name,
            **{key: queued[key] for key in ("chat_id", "cycle") if key in queued},
        },
        initiated_by=initiated_by,
    )

    _log(
        recheck_job,
        JobLog.Level.INFO,
        "Teacher recheck started",
        {"source_job_run_id": str(source_job_run.id), "teacher": teacher_name},
    )

    try:
        summary = run_teacher_recheck_for_job(recheck_job, teacher_name=teacher_name)
        recheck_job.result_json = {
            "source_job_run_id": str(source_job_run.id),
            "teacher": teacher_name,
            "summary": summary,
        }
        recheck_job.status = JobRun.Status.PARTIAL if summary.get("failed", 0) > 0 else JobRun.Status.SUCCESS
    except Exception as exc:
        _log(
            recheck_job,
            JobLog.Level.ERROR,
            f"Teacher recheck failed: {exc}",
            {"source_job_run_id": str(source_job_run.id), "teacher": teacher_name},
        )
        recheck_job.status = JobRun.Status.FAILED
        recheck_job.result_json = {
            "source_job_run_id": str(source_job_run.id),
            "teacher": teacher_name,
            "error": str(exc),
        }
    finally:
        recheck_job.finished_at = timezone.now()
        recheck_job.save(update_fields=["status", "result_json", "finished_at"])

    return recheck_job


def _claimed_at(job_run: JobRun):
    """When a worker took the run; its queue time when the marker has none."""

    from django.utils.dateparse import parse_datetime

    raw = ((job_run.params_json or {}).get("worker") or {}).get("claimed_at")
    return (parse_datetime(raw) if raw else None) or job_run.started_at


def enqueue_teacher_recheck_job(*, source_job_run: JobRun, contact, cycle: int) -> tuple[JobRun, bool]:
    """Queue the recheck the teacher asked for; (run, False) when one is already queued or running.

    The recheck asks OpenAI about every criterion, far longer than Telegram waits for the webhook
    to answer. Telegram then sends the same update again, so a repeat must not queue a second one.
    """

    active = JobRun.objects.filter(
        job_type=RECHECK_JOB_TYPE,
        status__in=[JobRun.Status.PENDING, JobRun.Status.RUNNING],
        params_json__source_job_run_id=str(source_job_run.id),
        params_json__teacher_name=contact.name,
    )
    # A recheck asks OpenAI about one teacher's criteria: minutes, not hours. One RUNNING for
    # longer since a worker took it was lost with its process; it must not swallow every later
    # confirmation of that teacher. Time is counted from the claim, not from queueing: a recheck
    # waiting behind a long mailing is not lost, and replacing it would burn a cycle for nothing.
    # A PENDING one is left to jobs.tasks.fail_stale_runs.
    stale_before = timezone.now() - timedelta(minutes=RECHECK_STALE_AFTER_MINUTES)
    for stuck in active.filter(status=JobRun.Status.RUNNING):
        if _claimed_at(stuck) >= stale_before:
            continue
        stuck.status = JobRun.Status.FAILED
        stuck.finished_at = timezone.now()
        stuck.result_json = {
            "error": {"type": "Abandoned", "message": f"still active after {RECHECK_STALE_AFTER_MINUTES} minutes"}
        }
        stuck.save(update_fields=["status", "finished_at", "result_json"])
    current = active.first()
    if current is not None:
        return current, False
    job_run = create_pending(
        job_type=RECHECK_JOB_TYPE,
        params={
            "source_job_run_id": str(source_job_run.id),
            "teacher_name": contact.name,
            "chat_id": str(contact.chat_id),
            "cycle": cycle,
        },
    )
    queue_job(job_run)
    return job_run, True


def send_recheck_result_feedback(contact, *, source_job_run: JobRun, recheck_job: JobRun, cycle: int) -> None:
    summary = ((recheck_job.result_json or {}).get("summary") or {})
    still_invalid = int(summary.get("still_invalid") or 0)
    failed = int(summary.get("failed") or 0)
    became_valid = int(summary.get("became_valid") or 0)
    checked = int(summary.get("checked") or 0)

    if still_invalid > 0 or failed > 0:
        text = (
            "Проверка обновлений завершена. Остались невалидные критерии.\n"
            f"Цикл: {cycle}.\n"
            f"Проверено: {checked}, исправлено: {became_valid}, осталось: {still_invalid}, ошибок AI: {failed}.\n"
            "Исправьте критерии и отправьте подтверждение снова."
        )
    else:
        text = (
            "Отлично, всё ок — невалидных критериев больше нет.\n"
            f"Цикл: {cycle}.\n"
            f"Проверено: {checked}, исправлено: {became_valid}."
        )

    send_telegram(contact.chat_id, text)
    log_step(
        job_run=source_job_run,
        level=JobLog.Level.INFO,
        message="Teacher recheck feedback sent",
        context={
            "teacher": contact.name,
            "chat_id": str(contact.chat_id),
            "recheck_job_id": str(recheck_job.id),
            "cycle": cycle,
            "still_invalid": still_invalid,
            "failed": failed,
        },
    )


def run_queued_job(job_run: JobRun) -> JobRun:
    """Adapter for `jobs.tasks.run_job`: the recheck, then the answer to the teacher."""

    from notifications.models import TeacherContact

    params = job_run.params_json or {}
    source_job_run = JobRun.objects.get(id=params["source_job_run_id"])
    cycle = int(params.get("cycle") or 1)
    recheck_job = run_teacher_recheck_job(
        source_job_run=source_job_run, teacher_name=params["teacher_name"], job_run=job_run
    )
    contact = TeacherContact.objects.filter(chat_id=str(params.get("chat_id") or "")).first()
    if contact is None:
        return recheck_job
    try:
        send_recheck_result_feedback(contact, source_job_run=source_job_run, recheck_job=recheck_job, cycle=cycle)
    except TelegramSendError:
        log_step(
            job_run=source_job_run,
            level=JobLog.Level.WARNING,
            message="Teacher recheck feedback send failed",
            context={
                "teacher": contact.name,
                "chat_id": str(contact.chat_id),
                "recheck_job_id": str(recheck_job.id),
                "cycle": cycle,
            },
        )
    return recheck_job
