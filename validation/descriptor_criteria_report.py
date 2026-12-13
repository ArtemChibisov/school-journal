from __future__ import annotations

import re
from datetime import timezone as datetime_timezone
from typing import Any
from zoneinfo import ZoneInfo

from django.utils import timezone

from jobs.models import JobLog, JobRun
from jobs.services import log_step
from journal_links.models import DescriptorCriteriaReportTarget

_GOOGLE_SHEET_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")

SUMMARY_SHEET = "Summary"
PROBLEMS_SHEET = "Problems"
ALL_SUBJECTS_SHEET = "All subjects"
TBILISI_TZ = ZoneInfo("Asia/Tbilisi")

COLOR_GREEN = {"red": 0.85, "green": 0.94, "blue": 0.85}
COLOR_YELLOW = {"red": 1.0, "green": 0.95, "blue": 0.8}
COLOR_RED = {"red": 0.98, "green": 0.8, "blue": 0.8}
COLOR_GRAY = {"red": 0.9, "green": 0.9, "blue": 0.9}
COLOR_HEADER = {"red": 0.93, "green": 0.94, "blue": 0.96}
MONTHS_RU = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря",
}

REPORT_COLUMNS = [
    ("class_code", "Класс"),
    ("subject_name", "Предмет"),
    ("teacher_name", "Учитель"),
    ("module_number", "Модуль"),
    ("descriptor_status", "Дескриптор"),
    ("criteria_status", "Критерии"),
    ("grades_status", "Оценки"),
    ("overall_status", "Статус"),
    ("sheet_url", "Ссылка на таблицу"),
]
ALL_SUBJECTS_HEADERS = [label for _key, label in REPORT_COLUMNS]
PROBLEMS_HEADERS = ALL_SUBJECTS_HEADERS


class DescriptorCriteriaReportError(RuntimeError):
    """Raised when descriptor/criteria Google report export fails."""


def extract_spreadsheet_id(url: str) -> str:
    match = _GOOGLE_SHEET_RE.search(url or "")
    if not match:
        raise DescriptorCriteriaReportError("Could not extract Google Spreadsheet id from report URL")
    return match.group(1)


def _safe_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _descriptor_status_label(value: Any) -> str:
    return {
        "filled": "Заполнен",
        "missing": "Не заполнен",
        "not_found": "Не найден",
    }.get(str(value or "").strip().lower(), str(value or "").strip())


def _criteria_status_label(value: Any) -> str:
    return {
        "filled": "Заполнены",
        "missing": "Не заполнены",
        "not_found": "Не найдены",
    }.get(str(value or "").strip().lower(), str(value or "").strip())


def _grades_status_label(value: Any) -> str:
    return {
        "ok": "Заполнены",
        "missing": "Не заполнены",
        "not_applicable": "Не применимо",
    }.get(str(value or "").strip().lower(), str(value or "").strip())


def _overall_status_label(value: Any) -> str:
    return {
        "ok": "OK",
        "problem": "Есть проблемы",
    }.get(str(value or "").strip().lower(), str(value or "").strip())


def _job_status_label(value: Any) -> str:
    return {
        "pending": "Ожидает",
        "running": "Выполняется",
        "success": "Успешно",
        "failed": "Ошибка",
        "partial": "Частично",
    }.get(str(value or "").strip().lower(), str(value or "").strip())


def _format_tbilisi_datetime(value) -> str:
    if value is None:
        return ""
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone=datetime_timezone.utc)
    local_value = value.astimezone(TBILISI_TZ)
    month = MONTHS_RU[local_value.month]
    return f"{local_value.day} {month} {local_value.year}, {local_value:%H:%M:%S} (Тбилиси)"


def _report_value(row: dict, key: str) -> Any:
    value = row.get(key)
    if key == "descriptor_status":
        return _descriptor_status_label(value)
    if key == "criteria_status":
        return _criteria_status_label(value)
    if key == "grades_status":
        return _grades_status_label(value)
    if key == "overall_status":
        return _overall_status_label(value)
    if key == "sheet_url":
        return "Открыть" if str(value or "").strip() else ""
    return _safe_value(value)


def _rows_from_dicts(rows: list[dict], columns: list[tuple[str, str]]) -> list[list[Any]]:
    return [[label for _key, label in columns]] + [[_report_value(row, key) for key, _label in columns] for row in rows]


def _hyperlink_specs_from_dicts(rows: list[dict], columns: list[tuple[str, str]]) -> list[dict[str, Any]]:
    try:
        column_index = [key for key, _label in columns].index("sheet_url")
    except ValueError:
        return []

    specs = []
    for row_index, row in enumerate(rows, start=1):
        url = str(row.get("sheet_url") or "").strip()
        if url:
            specs.append({"row_index": row_index, "column_index": column_index, "url": url})
    return specs


def _report_payload_item(title: str, rows: list[dict]) -> dict[str, Any]:
    return {
        "title": title,
        "values": _rows_from_dicts(rows, REPORT_COLUMNS),
        "hyperlinks": _hyperlink_specs_from_dicts(rows, REPORT_COLUMNS),
    }


def _summary_values(job_run: JobRun, *, report_status: str = "", report_updated_at: str = "") -> list[list[Any]]:
    result = job_run.result_json if isinstance(job_run.result_json, dict) else {}
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    report = result.get("report") if isinstance(result.get("report"), dict) else {}
    rows = [
        ("ID запуска", str(job_run.id)),
        ("Начало", job_run.started_at.isoformat() if job_run.started_at else ""),
        ("Завершение", job_run.finished_at.isoformat() if job_run.finished_at else ""),
        ("Статус запуска", _job_status_label(job_run.status)),
        ("Классов проверено", summary.get("classes_checked", 0)),
        ("Предметов проверено", summary.get("subjects_checked", 0)),
        ("Полностью заполнено", summary.get("fully_filled", 0)),
        ("Есть проблемы", summary.get("with_problems", 0)),
        ("Таблиц всего", summary.get("tables_total", 0)),
        ("Таблиц успешно", summary.get("tables_success", 0)),
        ("Таблиц с ошибкой", summary.get("tables_failed", 0)),
        ("Листов всего", summary.get("sheets_total", 0)),
        ("Листов проверено", summary.get("sheets_checked", 0)),
        ("Листов пропущено", summary.get("sheets_skipped", 0)),
        ("Статус Google-отчета", report_status or report.get("status", "")),
        ("Google-отчет обновлен", report_updated_at or report.get("updated_at_display", "") or report.get("updated_at", "")),
    ]
    return [["Показатель", "Значение"], *[[key, _safe_value(value)] for key, value in rows]]


def _sheet_title(raw_title: str, used_titles: set[str]) -> str:
    title = (raw_title or "Class").strip() or "Class"
    title = re.sub(r"[\[\]\*\?/\\:]", "-", title)[:100].strip() or "Class"
    base = title
    index = 2
    while title in used_titles:
        suffix = f" {index}"
        title = f"{base[: 100 - len(suffix)]}{suffix}"
        index += 1
    used_titles.add(title)
    return title


def build_descriptor_criteria_report_payload(
    job_run: JobRun,
    *,
    report_status: str = "",
    report_updated_at: str = "",
) -> list[dict[str, Any]]:
    result = job_run.result_json if isinstance(job_run.result_json, dict) else {}
    rows = [row for row in result.get("rows", []) if isinstance(row, dict)]
    problems = [row for row in rows if row.get("overall_status") != "ok"]

    payload = [
        {
            "title": SUMMARY_SHEET,
            "values": _summary_values(
                job_run,
                report_status=report_status,
                report_updated_at=report_updated_at,
            ),
        },
        _report_payload_item(PROBLEMS_SHEET, problems),
        _report_payload_item(ALL_SUBJECTS_SHEET, rows),
    ]

    used_titles = {SUMMARY_SHEET, PROBLEMS_SHEET, ALL_SUBJECTS_SHEET}
    for class_code in sorted({str(row.get("class_code") or "").strip() for row in rows if row.get("class_code")}):
        class_rows = [row for row in rows if str(row.get("class_code") or "").strip() == class_code]
        payload.append(_report_payload_item(_sheet_title(class_code, used_titles), class_rows))

    return payload


def _build_sheets_service():
    """The sheets API client as the configured account (`google_integration.credentials`)."""

    from googleapiclient.discovery import build

    from google_integration import credentials
    from google_integration.errors import GoogleIntegrationError

    try:
        creds = credentials.build_credentials()
    except GoogleIntegrationError as exc:
        raise DescriptorCriteriaReportError(exc.user_message) from exc
    return build("sheets", "v4", credentials=creds, cache_discovery=False)

def _quote_sheet_name(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def _sheet_metadata(service, spreadsheet_id: str) -> dict[str, int]:
    metadata = service.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets(properties(sheetId,title))").execute()
    return {sheet["properties"]["title"]: sheet["properties"].get("sheetId") for sheet in metadata.get("sheets", [])}


def _ensure_sheets(service, spreadsheet_id: str, titles: list[str]) -> dict[str, int]:
    title_to_id = _sheet_metadata(service, spreadsheet_id)
    existing_titles = set(title_to_id)
    requests = [{"addSheet": {"properties": {"title": title}}} for title in titles if title not in existing_titles]
    if requests:
        service.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}).execute()
        title_to_id = _sheet_metadata(service, spreadsheet_id)
    return title_to_id


def _background_color_request(sheet_id: int, row_index: int, column_index: int, color: dict[str, float]) -> dict[str, Any]:
    return {
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": row_index,
                "endRowIndex": row_index + 1,
                "startColumnIndex": column_index,
                "endColumnIndex": column_index + 1,
            },
            "cell": {"userEnteredFormat": {"backgroundColor": color}},
            "fields": "userEnteredFormat.backgroundColor",
        }
    }


def _hyperlink_request(sheet_id: int, row_index: int, column_index: int, url: str) -> dict[str, Any]:
    return {
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": row_index,
                "endRowIndex": row_index + 1,
                "startColumnIndex": column_index,
                "endColumnIndex": column_index + 1,
            },
            "cell": {
                "userEnteredFormat": {
                    "textFormat": {
                        "foregroundColor": {"red": 0.07, "green": 0.33, "blue": 0.8},
                        "underline": True,
                        "link": {"uri": url},
                    }
                }
            },
            "fields": "userEnteredFormat.textFormat",
        }
    }


def _header_format_requests(sheet_id: int, column_count: int) -> list[dict[str, Any]]:
    reset_column_count = max(column_count, 26)
    return [
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1000,
                    "startColumnIndex": 0,
                    "endColumnIndex": reset_column_count,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                        "textFormat": {"bold": False},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat)",
            }
        },
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": max(column_count, 1),
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": COLOR_HEADER,
                        "textFormat": {"bold": True},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat)",
            }
        },
        {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }
        },
        {
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": sheet_id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": max(column_count, 1),
                }
            }
        },
    ]


def _status_color(header: str, value: Any, row: dict[str, Any]) -> dict[str, float] | None:
    normalized_value = str(value or "").strip().lower()
    if header == "Дескриптор":
        return {"заполнен": COLOR_GREEN, "не заполнен": COLOR_YELLOW, "не найден": COLOR_RED}.get(normalized_value)
    if header == "Критерии":
        return {"заполнены": COLOR_GREEN, "не заполнены": COLOR_YELLOW, "не найдены": COLOR_RED}.get(normalized_value)
    if header == "Оценки":
        return {"заполнены": COLOR_GREEN, "не заполнены": COLOR_YELLOW, "не применимо": COLOR_GRAY}.get(normalized_value)
    if header == "Статус":
        return {"ok": COLOR_GREEN, "есть проблемы": COLOR_RED}.get(normalized_value)
    return None


def _format_requests_for_values(
    sheet_id: int,
    values: list[list[Any]],
    hyperlinks: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not values:
        return []

    headers = [str(header) for header in values[0]]
    requests = _header_format_requests(sheet_id, len(headers))
    headers_to_format = {
        "Дескриптор",
        "Критерии",
        "Оценки",
        "Статус",
    }
    for row_index, row_values in enumerate(values[1:], start=1):
        row = {header: row_values[index] if index < len(row_values) else "" for index, header in enumerate(headers)}
        for column_index, header in enumerate(headers):
            if header not in headers_to_format:
                continue
            value = row_values[column_index] if column_index < len(row_values) else ""
            color = _status_color(header, value, row)
            if color:
                requests.append(_background_color_request(sheet_id, row_index, column_index, color))
    for link in hyperlinks or []:
        requests.append(_hyperlink_request(sheet_id, int(link["row_index"]), int(link["column_index"]), str(link["url"])))
    return requests


def _apply_report_formatting(service, spreadsheet_id: str, payload: list[dict[str, Any]], title_to_id: dict[str, int]) -> None:
    requests: list[dict[str, Any]] = []
    for item in payload:
        sheet_id = title_to_id.get(item["title"])
        if sheet_id is None:
            continue
        requests.extend(_format_requests_for_values(sheet_id, item["values"], item.get("hyperlinks", [])))
    if requests:
        service.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}).execute()


def _write_payload(service, spreadsheet_id: str, payload: list[dict[str, Any]]) -> None:
    titles = [item["title"] for item in payload]
    title_to_id = _ensure_sheets(service, spreadsheet_id, titles)
    ranges_to_clear = []
    data_to_update = []
    for item in payload:
        quoted_title = _quote_sheet_name(item["title"])
        ranges_to_clear.append(f"{quoted_title}!A:Z")
        data_to_update.append({"range": f"{quoted_title}!A1", "values": item["values"]})

    if ranges_to_clear:
        service.spreadsheets().values().batchClear(
            spreadsheetId=spreadsheet_id,
            body={"ranges": ranges_to_clear},
        ).execute()
    if data_to_update:
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "RAW", "data": data_to_update},
        ).execute()
    _apply_report_formatting(service, spreadsheet_id, payload, title_to_id)


def update_descriptor_criteria_google_report(job_run: JobRun) -> dict[str, Any]:
    target = DescriptorCriteriaReportTarget.objects.filter(is_active=True).order_by("-updated_at", "-id").first()
    if target is None:
        report = {"status": "not_configured"}
        log_step(job_run=job_run, level=JobLog.Level.INFO, message="Report update skipped", context=report)
        return report

    if job_run.status not in {JobRun.Status.SUCCESS, JobRun.Status.PARTIAL}:
        report = {"status": "skipped", "target_id": target.id, "reason": f"job_status_{job_run.status}"}
        log_step(job_run=job_run, level=JobLog.Level.INFO, message="Report update skipped", context=report)
        return report

    try:
        updated_at = timezone.now()
        updated_at_display = _format_tbilisi_datetime(updated_at)
        payload = build_descriptor_criteria_report_payload(
            job_run,
            report_status="updated",
            report_updated_at=updated_at_display,
        )
        log_step(
            job_run=job_run,
            level=JobLog.Level.INFO,
            message="Report update started",
            context={"target_id": target.id, "sheets_count": len(payload)},
        )
        spreadsheet_id = extract_spreadsheet_id(target.google_sheet_url)
        service = _build_sheets_service()
        _write_payload(service, spreadsheet_id, payload)
        report = {
            "status": "updated",
            "target_id": target.id,
            "updated_at": updated_at.isoformat(),
            "updated_at_display": updated_at_display,
            "sheets": [item["title"] for item in payload],
        }
        log_step(job_run=job_run, level=JobLog.Level.INFO, message="Report update succeeded", context=report)
        return report
    except Exception as exc:  # noqa: BLE001
        report = {"status": "failed", "target_id": target.id, "error": str(exc)}
        log_step(job_run=job_run, level=JobLog.Level.ERROR, message="Report update failed", context=report)
        return report
