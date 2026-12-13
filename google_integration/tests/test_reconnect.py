"""A token Google no longer accepts says "reconnect Google" instead of a server error."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from google.auth.exceptions import RefreshError, TransportError

from google_integration.credentials import RECONNECT_MESSAGE, oauth_token_credentials
from google_integration.errors import CATEGORY_INVALID_CONFIG, CATEGORY_NETWORK, GoogleIntegrationError
from google_integration.status import get_connection_status
from school_years.models import SchoolYear


def _expired_token() -> dict:
    expiry = datetime.now(dt_timezone.utc) - timedelta(hours=1)
    return {
        "token": "old-access-token",
        "refresh_token": "refresh-token",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "token_uri": "https://oauth2.googleapis.com/token",
        "scopes": ["https://www.googleapis.com/auth/drive"],
        "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }


class TokenFileTestCase(TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in self.dir.iterdir()] and None)
        self.token_path = self.dir / "rt.json"
        self.secret_path = self.dir / "client_secret.json"
        self.token_path.write_text(json.dumps(_expired_token()), encoding="utf-8")
        self.secret_path.write_text("{}", encoding="utf-8")
        env = patch.dict(
            os.environ,
            {
                "GOOGLE_ACCESS_MODE": "oauth_owner",
                "GOOGLE_OAUTH_TOKEN_PATH": str(self.token_path),
                "GOOGLE_OAUTH_CLIENT_SECRET_PATH": str(self.secret_path),
            },
        )
        env.start()
        self.addCleanup(env.stop)


class RefreshFailureTests(TokenFileTestCase):
    def _assert_reconnect(self, error: GoogleIntegrationError):
        self.assertEqual(error.category, CATEGORY_INVALID_CONFIG)
        self.assertEqual(error.user_message, RECONNECT_MESSAGE)

    def test_a_revoked_refresh_token_asks_to_reconnect(self):
        with patch(
            "google.oauth2.credentials.Credentials.refresh", side_effect=RefreshError("invalid_grant: Token has been expired or revoked.")
        ):
            with self.assertRaises(GoogleIntegrationError) as raised:
                oauth_token_credentials(self.token_path)

        self._assert_reconnect(raised.exception)

    def test_google_unreachable_during_refresh_is_a_network_error_not_a_reconnect(self):
        """Reconnecting would not help: the token may be fine, Google was just out of reach."""

        with patch("google.oauth2.credentials.Credentials.refresh", side_effect=TransportError("connection reset")):
            with self.assertRaises(GoogleIntegrationError) as raised:
                oauth_token_credentials(self.token_path)

        self.assertEqual(raised.exception.category, CATEGORY_NETWORK)
        self.assertTrue(get_connection_status()["is_ready"])

    def test_a_broken_token_file_asks_to_reconnect(self):
        self.token_path.write_text("{not json", encoding="utf-8")

        with self.assertRaises(GoogleIntegrationError) as raised:
            oauth_token_credentials(self.token_path)

        self._assert_reconnect(raised.exception)

    def test_a_failed_refresh_shows_on_the_status_screen(self):
        with patch("google.oauth2.credentials.Credentials.refresh", side_effect=RefreshError("invalid_grant")):
            with self.assertRaises(GoogleIntegrationError):
                oauth_token_credentials(self.token_path)

        status = get_connection_status()

        self.assertFalse(status["is_ready"])
        self.assertIn("подключите Google заново", status["blocker"])

    def test_a_successful_refresh_clears_the_broken_state(self):
        with patch("google.oauth2.credentials.Credentials.refresh", side_effect=RefreshError("invalid_grant")):
            with self.assertRaises(GoogleIntegrationError):
                oauth_token_credentials(self.token_path)

        def refresh(creds, request):
            creds.token = "new-access-token"
            creds.expiry = datetime.utcnow() + timedelta(hours=1)

        with patch("google.oauth2.credentials.Credentials.refresh", autospec=True, side_effect=refresh):
            oauth_token_credentials(self.token_path)

        self.assertTrue(get_connection_status()["is_ready"])


class AtomicTokenWriteTests(TokenFileTestCase):
    def test_the_refreshed_token_replaces_the_file_in_one_step(self):
        """Web, worker and scheduler refresh in parallel; a reader must never see half a file."""

        def refresh(creds, request):
            creds.token = "new-access-token"
            creds.expiry = datetime.utcnow() + timedelta(hours=1)

        real_replace = os.replace
        replaced = []

        def spy(src, dst):
            replaced.append((Path(src).parent, Path(dst)))
            return real_replace(src, dst)

        with patch("google.oauth2.credentials.Credentials.refresh", autospec=True, side_effect=refresh), patch(
            "google_integration.credentials.os.replace", side_effect=spy
        ):
            oauth_token_credentials(self.token_path)

        self.assertEqual(replaced, [(self.dir, self.token_path)])
        self.assertEqual(json.loads(self.token_path.read_text(encoding="utf-8"))["token"], "new-access-token")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["client_secret.json", "rt.json"])


class ReconnectViewTests(TokenFileTestCase):
    def test_the_preflight_shows_the_message_instead_of_a_server_error(self):
        user = get_user_model().objects.create_user("zavuch", password="pwd-for-tests")
        user.user_permissions.add(
            *Permission.objects.filter(codename__in=["view_jobrun", "change_classsheetlink"])
        )
        self.client.force_login(user)
        year = SchoolYear.objects.create(name="25/26")

        with patch("google.oauth2.credentials.Credentials.refresh", side_effect=RefreshError("invalid_grant")):
            response = self.client.post(
                reverse("google_integration:run_access_preflight"), {"school_year": year.pk}, follow=True
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, RECONNECT_MESSAGE)
