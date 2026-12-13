"""Google credentials as an environment setting.

DEV-0207. A school year stores links to folders and spreadsheets, never a token. Which Google
account performs the calls is decided by the environment: an OAuth owner locally, an OAuth
owner or a service account on the server. Moving between environments means re-authorising
Google, not recreating the school year.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from admin_panel.google_oauth import (
    GOOGLE_DRIVE_SCOPE,
    GOOGLE_SHEETS_SCOPE,
    get_google_oauth_client_secret_path,
    get_google_oauth_token_path,
)

from .errors import CATEGORY_INVALID_CONFIG, CATEGORY_NETWORK, GoogleIntegrationError

ACCESS_MODE_PUBLIC = "public_link"
ACCESS_MODE_OAUTH_OWNER = "oauth_owner"
ACCESS_MODE_SERVICE_ACCOUNT = "service_account"
ACCESS_MODE_DEFAULT = ACCESS_MODE_OAUTH_OWNER

ACCESS_MODES = (ACCESS_MODE_PUBLIC, ACCESS_MODE_OAUTH_OWNER, ACCESS_MODE_SERVICE_ACCOUNT)

# Everything this layer does - creating folders, copying a template, writing a monitoring
# sheet - needs write access to both APIs.
DEFAULT_SCOPES = (GOOGLE_DRIVE_SCOPE, GOOGLE_SHEETS_SCOPE)

RECONNECT_MESSAGE = "Google больше не принимает сохранённый доступ — подключите Google заново на странице «Google»."


def get_access_mode() -> str:
    mode = (os.getenv("GOOGLE_ACCESS_MODE") or ACCESS_MODE_DEFAULT).strip().lower()
    if mode not in ACCESS_MODES:
        raise GoogleIntegrationError(
            CATEGORY_INVALID_CONFIG,
            f"Invalid GOOGLE_ACCESS_MODE {mode!r}. Allowed: {', '.join(ACCESS_MODES)}.",
            context={"mode": mode},
        )
    return mode


def get_service_account_path() -> Path:
    raw = (os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON_PATH") or "").strip()
    if not raw:
        raise GoogleIntegrationError(
            CATEGORY_INVALID_CONFIG,
            "GOOGLE_SERVICE_ACCOUNT_JSON_PATH is required for service_account access mode.",
        )
    return Path(raw)


def _require(path: Path, env_name: str) -> Path:
    if not path.exists():
        raise GoogleIntegrationError(
            CATEGORY_INVALID_CONFIG,
            f"{env_name} file does not exist: {path}",
            context={"path": str(path)},
        )
    return path


def _oauth_owner_credentials(scopes: tuple[str, ...]):
    token_path = _require(get_google_oauth_token_path(), "GOOGLE_OAUTH_TOKEN_PATH")
    _require(get_google_oauth_client_secret_path(), "GOOGLE_OAUTH_CLIENT_SECRET_PATH")
    return oauth_token_credentials(token_path, scopes)


def broken_token_marker(token_path: Path) -> Path:
    """A file beside the token that says Google refused it; the status screen reads it.

    A file, not the database or a cache: web, worker and scheduler share the token's volume, and
    the status screen must not call Google to find out.
    """

    token_path = Path(token_path)
    return token_path.with_name(token_path.name + ".broken")


def write_token(token_path: Path, content: str) -> None:
    """Replace the token file in one step and forget any earlier refusal.

    Web, worker and scheduler refresh the same token; written in place, a reader could see half
    a file. A temporary file in the same directory and `os.replace` make the swap atomic.
    """

    token_path = Path(token_path)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=token_path.parent, prefix=f".{token_path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as temp:
            temp.write(content)
        os.replace(temp_name, token_path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    broken_token_marker(token_path).unlink(missing_ok=True)


def _reconnect(token_path: Path, reason: str) -> GoogleIntegrationError:
    from django.utils import timezone

    try:
        broken_token_marker(token_path).write_text(
            json.dumps({"at": timezone.now().isoformat(), "reason": reason[:500]}), encoding="utf-8"
        )
    except OSError:
        pass
    return GoogleIntegrationError(
        CATEGORY_INVALID_CONFIG,
        f"Google refused the saved OAuth token: {reason}",
        user_message=RECONNECT_MESSAGE,
        context={"token_path": str(token_path)},
    )


def oauth_token_credentials(token_path: Path, scopes: tuple[str, ...] = DEFAULT_SCOPES):
    """Credentials from one saved OAuth token, whichever account it belongs to.

    The environment names a single token. A job that has to act as two accounts in turn - handing
    files from one to the other - names the second token itself.

    A token Google no longer accepts (revoked, expired refresh token, a broken file) raises
    `GoogleIntegrationError` with `RECONNECT_MESSAGE`, never the library's own exception, so
    every page shows the way out instead of a server error.
    """

    token_path = _require(Path(token_path), "OAuth token")

    from google.auth.exceptions import RefreshError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    try:
        creds = Credentials.from_authorized_user_file(str(token_path), list(scopes))
    except (ValueError, KeyError, OSError) as exc:  # json.JSONDecodeError is a ValueError
        raise _reconnect(token_path, f"unreadable token file: {exc}") from exc
    if creds.valid:
        return creds

    if not (creds.expired and creds.refresh_token):
        raise _reconnect(token_path, "the token is invalid and carries no refresh token")

    try:
        creds.refresh(Request())
    except RefreshError as exc:
        raise _reconnect(token_path, str(exc)) from exc
    except TransportError as exc:
        # Google could not be reached: try again later, the token itself may be fine.
        raise GoogleIntegrationError(
            CATEGORY_NETWORK, f"Could not reach Google to refresh the token: {exc}"
        ) from exc
    # Persist the refreshed access token so the next process does not repeat the round trip.
    write_token(token_path, creds.to_json())
    return creds


def _service_account_credentials(scopes: tuple[str, ...]):
    creds_path = _require(get_service_account_path(), "GOOGLE_SERVICE_ACCOUNT_JSON_PATH")

    from google.oauth2 import service_account

    return service_account.Credentials.from_service_account_file(str(creds_path), scopes=list(scopes))


def build_credentials(scopes: tuple[str, ...] = DEFAULT_SCOPES):
    """Return Google credentials for the configured access mode.

    `public_link` has no credentials: it only works for anonymous export URLs, which this
    layer does not use.
    """

    mode = get_access_mode()

    if mode == ACCESS_MODE_OAUTH_OWNER:
        return _oauth_owner_credentials(tuple(scopes))
    if mode == ACCESS_MODE_SERVICE_ACCOUNT:
        return _service_account_credentials(tuple(scopes))

    raise GoogleIntegrationError(
        CATEGORY_INVALID_CONFIG,
        "GOOGLE_ACCESS_MODE=public_link cannot create or modify files. "
        "Use oauth_owner or service_account.",
        context={"mode": mode},
    )


def authorized_session(scopes: tuple[str, ...] = DEFAULT_SCOPES):
    """An HTTP session signed with the configured account, for URLs the API clients do not cover.

    Workbook export (`/export?format=xlsx`) is one: it is a plain download, not an API call.
    """

    from google.auth.transport.requests import AuthorizedSession

    return AuthorizedSession(build_credentials(scopes))


def describe_access() -> dict:
    """Configuration snapshot for the status screen. Never returns secret material."""

    try:
        mode: str | None = get_access_mode()
        mode_error = ""
    except GoogleIntegrationError as exc:
        mode = None
        mode_error = exc.technical_message

    client_secret_path = get_google_oauth_client_secret_path()
    token_path = get_google_oauth_token_path()
    service_account_raw = (os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON_PATH") or "").strip()
    service_account_path = Path(service_account_raw) if service_account_raw else None

    return {
        "mode": mode,
        "mode_error": mode_error,
        "client_secret_path": str(client_secret_path),
        "client_secret_exists": client_secret_path.exists(),
        "token_path": str(token_path),
        "token_exists": token_path.exists(),
        "service_account_path": str(service_account_path) if service_account_path else "",
        "service_account_exists": bool(service_account_path and service_account_path.exists()),
    }
