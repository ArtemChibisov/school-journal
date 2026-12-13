"""Every caller gets Google credentials from `google_integration.credentials`.

Before, five modules each read GOOGLE_ACCESS_MODE and the token file themselves: one rejected
service_account, none mapped a `/app/...` token path outside Docker, and none turned a refused
token into "reconnect Google".
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import TestCase

from google_integration.credentials import RECONNECT_MESSAGE
from google_integration.errors import CATEGORY_INVALID_CONFIG, GoogleIntegrationError
from journal_links.models import ClassSheetLink

SHEET_URL = "https://docs.google.com/spreadsheets/d/abc123abc123abc123/edit#gid=0"
REFUSED = GoogleIntegrationError(CATEGORY_INVALID_CONFIG, "refused", user_message=RECONNECT_MESSAGE)


def _session(content=b"xlsx-bytes", status=200):
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=status, content=content, text="")
    return session


class WorkbookFetchTests(TestCase):
    def setUp(self):
        self.link = ClassSheetLink.objects.create(
            class_code="4A", subject_name="", google_sheet_url=SHEET_URL, is_active=True
        )

    def _fetch(self, mode, session=None):
        from validation.job_runner import fetch_workbook_for_link

        with patch.dict(os.environ, {"GOOGLE_ACCESS_MODE": mode}), patch(
            "google_integration.credentials.authorized_session", return_value=session or _session()
        ):
            path = fetch_workbook_for_link(self.link)
        self.addCleanup(lambda: Path(path).unlink(missing_ok=True))
        return path

    def test_a_service_account_can_read_journals(self):
        path = self._fetch("service_account")

        self.assertEqual(Path(path).read_bytes(), b"xlsx-bytes")

    def test_the_oauth_owner_reads_through_the_shared_session(self):
        session = _session()

        self._fetch("oauth_owner", session)

        self.assertIn("/export?format=xlsx", session.get.call_args.args[0])

    def test_a_token_path_written_for_docker_is_found_outside_it(self):
        from validation.job_runner import fetch_workbook_for_link

        env = {
            "GOOGLE_ACCESS_MODE": "oauth_owner",
            "GOOGLE_OAUTH_TOKEN_PATH": "/app/creds/google/rt.json",
            "GOOGLE_OAUTH_CLIENT_SECRET_PATH": "/app/creds/google/client_secret.json",
        }
        with patch.dict(os.environ, env):
            with self.assertRaises(GoogleIntegrationError) as raised:
                fetch_workbook_for_link(self.link)

        expected = str(Path(settings.BASE_DIR, "creds", "google", "rt.json"))
        self.assertIn(expected, raised.exception.technical_message)

    def test_a_refused_token_asks_to_reconnect(self):
        from validation.job_runner import fetch_workbook_for_link

        with patch.dict(os.environ, {"GOOGLE_ACCESS_MODE": "oauth_owner"}), patch(
            "google_integration.credentials.build_credentials", side_effect=REFUSED
        ):
            with self.assertRaises(GoogleIntegrationError) as raised:
                fetch_workbook_for_link(self.link)

        self.assertEqual(raised.exception.user_message, RECONNECT_MESSAGE)


class DescriptorDownloadTests(TestCase):
    def test_every_authorized_mode_reads_through_the_shared_session(self):
        from pipeline.services_download import _download_bytes

        for mode in ("oauth_owner", "service_account"):
            with self.subTest(mode=mode), patch(
                "google_integration.credentials.authorized_session", return_value=_session(b"data")
            ):
                self.assertEqual(_download_bytes(SHEET_URL, mode), b"data")

    def test_a_refused_token_is_reported_with_the_reconnect_message(self):
        from pipeline.services_download import DescriptorDownloadError, _download_bytes

        with patch("google_integration.credentials.build_credentials", side_effect=REFUSED):
            with self.assertRaises(DescriptorDownloadError) as raised:
                _download_bytes(SHEET_URL, "oauth_owner")

        self.assertIn(RECONNECT_MESSAGE, str(raised.exception))


class ApiServiceTests(TestCase):
    """PDF conversion, DOCX upload and the fill-check report build their API clients the same way."""

    def _cases(self):
        from pipeline import services_pdf, services_upload
        from validation import descriptor_criteria_report

        return [
            ("pdf", services_pdf._build_google_drive_service, services_pdf.PdfConversionError),
            ("upload", services_upload._build_drive_service, services_upload.ReviewUploadError),
            (
                "report",
                descriptor_criteria_report._build_sheets_service,
                descriptor_criteria_report.DescriptorCriteriaReportError,
            ),
        ]

    def test_each_builds_its_client_from_the_shared_credentials(self):
        creds = object()
        for name, build_service, _ in self._cases():
            with self.subTest(service=name), patch(
                "google_integration.credentials.build_credentials", return_value=creds
            ), patch("googleapiclient.discovery.build") as build:
                build_service()

                self.assertIs(build.call_args.kwargs["credentials"], creds)

    def test_each_reports_a_refused_token_with_the_reconnect_message(self):
        for name, build_service, error_type in self._cases():
            with self.subTest(service=name), patch(
                "google_integration.credentials.build_credentials", side_effect=REFUSED
            ):
                with self.assertRaises(error_type) as raised:
                    build_service()

                self.assertIn(RECONNECT_MESSAGE, str(raised.exception))
