from __future__ import annotations

import re
import socket
import tempfile
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

from django.utils import timezone

from jobs.models import JobLog, JobRun
from jobs.services import log_step
from journal_links.models import ClassSheetLink

GOOGLE_ACCESS_MODE_PUBLIC = "public_link"
GOOGLE_ACCESS_MODE_OAUTH_OWNER = "oauth_owner"
GOOGLE_ACCESS_MODE_SERVICE_ACCOUNT = "service_account"
_GOOGLE_SHEET_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")


class DescriptorDownloadError(RuntimeError):
    """Raised when descriptor workbook download fails."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def get_google_access_mode() -> str:
    from google_integration.credentials import get_access_mode
    from google_integration.errors import GoogleIntegrationError

    try:
        mode = get_access_mode()
    except GoogleIntegrationError as exc:
        raise DescriptorDownloadError("invalid_mode", exc.technical_message) from exc
    return mode


def _extract_google_sheet_file_id(url: str) -> str | None:
    match = _GOOGLE_SHEET_RE.search(url or "")
    if not match:
        return None
    return match.group(1)


def _extract_gid(url: str) -> str | None:
    parsed = urlparse(url)
    query_gid = parse_qs(parsed.query).get("gid", [None])[0]
    if query_gid:
        return query_gid

    if parsed.fragment:
        for part in parsed.fragment.split("&"):
            if part.startswith("gid="):
                return part.replace("gid=", "", 1)

    return None


def _build_export_url(url: str) -> str:
    file_id = _extract_google_sheet_file_id(url)
    if not file_id:
        raise DescriptorDownloadError("invalid_url", f"Could not extract file id from URL: {url}")

    export_url = f"https://docs.google.com/spreadsheets/d/{file_id}/export?format=xlsx"
    gid = _extract_gid(url)
    if gid:
        export_url = f"{export_url}&gid={gid}"
    return export_url


def _map_http_error(exc: HTTPError) -> DescriptorDownloadError:
    if exc.code in {401, 403}:
        return DescriptorDownloadError(str(exc.code), f"HTTP {exc.code}: unauthorized access")
    return DescriptorDownloadError("http_error", f"HTTP {exc.code}")


def _download_public_link(url: str) -> bytes:
    export_url = _build_export_url(url)
    try:
        with urlopen(export_url, timeout=30) as response:
            return response.read()
    except HTTPError as exc:
        raise _map_http_error(exc) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise DescriptorDownloadError("timeout", "Public download timed out") from exc
    except URLError as exc:
        raise DescriptorDownloadError("network", f"Public download failed: {exc.reason}") from exc


def _download_authorized(url: str) -> bytes:
    """Export as the configured account; credentials come from `google_integration.credentials`."""

    from google_integration import credentials
    from google_integration.errors import GoogleIntegrationError

    export_url = _build_export_url(url)
    try:
        session = credentials.authorized_session()
    except GoogleIntegrationError as exc:
        raise DescriptorDownloadError("invalid_config", exc.user_message) from exc
    response = session.get(export_url, timeout=30)
    if response.status_code >= 400:
        if response.status_code in {401, 403}:
            raise DescriptorDownloadError(str(response.status_code), f"HTTP {response.status_code}: unauthorized access")
        raise DescriptorDownloadError("http_error", f"Authorized download failed HTTP {response.status_code}")
    return response.content


def _download_bytes(url: str, mode: str) -> bytes:
    if mode == GOOGLE_ACCESS_MODE_PUBLIC:
        return _download_public_link(url)
    if mode in {GOOGLE_ACCESS_MODE_OAUTH_OWNER, GOOGLE_ACCESS_MODE_SERVICE_ACCOUNT}:
        return _download_authorized(url)
    raise DescriptorDownloadError("invalid_mode", f"Unsupported mode: {mode}")


def _resolve_links(links: Iterable[ClassSheetLink] | None, class_code: str | None) -> list[ClassSheetLink]:
    if links is not None:
        return list(links)

    queryset = ClassSheetLink.objects.filter(is_active=True)
    if class_code:
        queryset = queryset.filter(class_code=class_code)
    return list(queryset.order_by("id"))


def run_download_descriptors_step(
    *,
    links: Iterable[ClassSheetLink] | None = None,
    class_code: str | None = None,
    job_run: JobRun | None = None,
) -> dict:
    selected_links = _resolve_links(links, class_code)
    files: list[dict] = []
    success_count = 0
    failed_count = 0
    access_mode = get_google_access_mode()

    for link in selected_links:
        if job_run:
            log_step(
                job_run=job_run,
                level=JobLog.Level.INFO,
                message="Download started",
                context={"link_id": link.id, "class_code": link.class_code, "mode": access_mode},
            )

        try:
            data = _download_bytes(link.google_sheet_url, access_mode)
        except DescriptorDownloadError as exc:
            if access_mode in {GOOGLE_ACCESS_MODE_OAUTH_OWNER, GOOGLE_ACCESS_MODE_SERVICE_ACCOUNT}:
                try:
                    data = _download_public_link(link.google_sheet_url)
                    if job_run:
                        log_step(
                            job_run=job_run,
                            level=JobLog.Level.WARNING,
                            message="Private mode failed, fallback to public_link succeeded",
                            context={"link_id": link.id, "class_code": link.class_code, "error": str(exc)},
                        )
                except DescriptorDownloadError as fallback_exc:
                    failed_count += 1
                    files.append(
                        {
                            "link_id": link.id,
                            "class_code": link.class_code,
                            "subject_name": link.subject_name,
                            "status": "failed",
                            "error": str(fallback_exc),
                            "error_code": fallback_exc.category,
                        }
                    )
                    if job_run:
                        log_step(
                            job_run=job_run,
                            level=JobLog.Level.ERROR,
                            message=f"Download failed: {fallback_exc}",
                            context={
                                "link_id": link.id,
                                "class_code": link.class_code,
                                "error_code": fallback_exc.category,
                            },
                        )
                    continue
            else:
                failed_count += 1
                files.append(
                    {
                        "link_id": link.id,
                        "class_code": link.class_code,
                        "subject_name": link.subject_name,
                        "status": "failed",
                        "error": str(exc),
                        "error_code": exc.category,
                    }
                )
                if job_run:
                    log_step(
                        job_run=job_run,
                        level=JobLog.Level.ERROR,
                        message=f"Download failed: {exc}",
                        context={"link_id": link.id, "class_code": link.class_code, "error_code": exc.category},
                    )
                continue
        except Exception as exc:
            failed_count += 1
            files.append(
                {
                    "link_id": link.id,
                    "class_code": link.class_code,
                    "subject_name": link.subject_name,
                    "status": "failed",
                    "error": str(exc),
                    "error_code": "unknown_error",
                }
            )
            if job_run:
                log_step(
                    job_run=job_run,
                    level=JobLog.Level.ERROR,
                    message=f"Download failed: {exc}",
                    context={"link_id": link.id, "class_code": link.class_code, "error_code": "unknown_error"},
                )
            continue

        with tempfile.NamedTemporaryFile(prefix="descriptor_", suffix=".xlsx", delete=False) as tmp_file:
            tmp_file.write(data)
            path = Path(tmp_file.name)

        size_bytes = path.stat().st_size
        success_count += 1
        files.append(
            {
                "link_id": link.id,
                "class_code": link.class_code,
                "subject_name": link.subject_name,
                "status": "success",
                "path": str(path),
                "size_bytes": size_bytes,
                "downloaded_at": timezone.now().isoformat(),
            }
        )
        if job_run:
            log_step(
                job_run=job_run,
                level=JobLog.Level.INFO,
                message="Download succeeded",
                context={
                    "link_id": link.id,
                    "class_code": link.class_code,
                    "path": str(path),
                    "size_bytes": size_bytes,
                },
            )

    return {
        "downloads_total": len(selected_links),
        "downloads_success": success_count,
        "downloads_failed": failed_count,
        "files": files,
    }
