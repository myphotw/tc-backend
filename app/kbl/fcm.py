"""Lazy, single-installation Firebase Cloud Messaging for Today's KBL."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from pathlib import Path
import stat
from threading import Lock
from typing import TYPE_CHECKING

from app.common.config import settings

if TYPE_CHECKING:
    from firebase_admin import App, messaging


logger = logging.getLogger(__name__)
KBL_FIREBASE_PROJECT_ID = "kblnoty"
_APP_NAME = "tc-backend-kbl-fcm"
_APP_LOCK = Lock()


class KblFcmError(RuntimeError):
    """FCM failure with a stable code and no provider payload."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _failure(code: str, error: Exception | None = None) -> KblFcmError:
    logger.warning(
        "KBL FCM failure code=%s exception_type=%s",
        code,
        type(error).__name__ if error is not None else KblFcmError.__name__,
    )
    return KblFcmError(code)


def _load_sdk():
    try:
        import firebase_admin
        from firebase_admin import credentials, exceptions, messaging
    except ImportError as exc:
        raise _failure("FCM_SDK_UNAVAILABLE", exc) from None
    return firebase_admin, credentials, messaging, exceptions


def _credential_path() -> Path:
    configured = (settings.KBL_FCM_SERVICE_ACCOUNT_FILE or "").strip()
    if not configured:
        raise _failure("FCM_NOT_CONFIGURED")
    path = Path(configured)
    try:
        mode = path.stat().st_mode
    except FileNotFoundError as exc:
        raise _failure("FCM_CREDENTIAL_NOT_FOUND", exc) from None
    except (OSError, ValueError) as exc:
        raise _failure("FCM_CREDENTIAL_UNREADABLE", exc) from None
    if not stat.S_ISREG(mode):
        raise _failure("FCM_CREDENTIAL_NOT_FILE")
    return path


def initialize_firebase_app() -> App:
    """Get or initialize the named KBL app; never use ADC or the default app."""
    path = _credential_path()
    firebase_admin, credentials, _, _ = _load_sdk()
    with _APP_LOCK:
        try:
            app = firebase_admin.get_app(name=_APP_NAME)
        except ValueError:
            try:
                credential = credentials.Certificate(str(path))
            except FileNotFoundError as exc:
                raise _failure("FCM_CREDENTIAL_NOT_FOUND", exc) from None
            except OSError as exc:
                raise _failure("FCM_CREDENTIAL_UNREADABLE", exc) from None
            except Exception as exc:
                raise _failure("FCM_INVALID_CREDENTIAL", exc) from None

            if credential.project_id != KBL_FIREBASE_PROJECT_ID:
                raise _failure("FCM_PROJECT_MISMATCH")
            try:
                app = firebase_admin.initialize_app(
                    credential,
                    options={"projectId": KBL_FIREBASE_PROJECT_ID, "httpTimeout": 10},
                    name=_APP_NAME,
                )
            except Exception as exc:
                raise _failure("FCM_INITIALIZATION_FAILED", exc) from None
        if app.project_id != KBL_FIREBASE_PROJECT_ID:
            raise _failure("FCM_PROJECT_MISMATCH")
        return app


def build_message(
    installation_id: str,
    *,
    title: str | None = None,
    body: str | None = None,
    data: Mapping[str, str] | None = None,
) -> messaging.Message:
    """Build a message for an FCM-registered FID without reading credentials."""
    if (
        not isinstance(installation_id, str)
        or not installation_id
        or not installation_id.isprintable()
        or any(char.isspace() for char in installation_id)
    ):
        raise _failure("FCM_INVALID_INSTALLATION_ID")
    if (
        (title is not None and not isinstance(title, str))
        or (body is not None and not isinstance(body, str))
        or (data is not None and not isinstance(data, Mapping))
    ):
        raise _failure("FCM_INVALID_MESSAGE")
    payload = dict(data) if data is not None else None
    if (
        not (title or body or payload)
        or (payload is not None and any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in payload.items()
        ))
    ):
        raise _failure("FCM_INVALID_MESSAGE")
    _, _, messaging, _ = _load_sdk()
    try:
        notification = messaging.Notification(title=title, body=body) if title or body else None
        return messaging.Message(fid=installation_id, notification=notification, data=payload)
    except (TypeError, ValueError) as exc:
        raise _failure("FCM_INVALID_MESSAGE", exc) from None


def send_to_installation(
    installation_id: str,
    *,
    title: str | None = None,
    body: str | None = None,
    data: Mapping[str, str] | None = None,
) -> str:
    """Send to the caller's latest FCM-registered FID and return the message ID."""
    app = initialize_firebase_app()
    message = build_message(installation_id, title=title, body=body, data=data)
    _, _, messaging, exceptions = _load_sdk()
    try:
        return messaging.send(message, app=app)
    except messaging.UnregisteredError as exc:
        raise _failure("FCM_UNREGISTERED", exc) from None
    except messaging.SenderIdMismatchError as exc:
        raise _failure("FCM_SENDER_ID_MISMATCH", exc) from None
    except messaging.QuotaExceededError as exc:
        raise _failure("FCM_QUOTA_EXCEEDED", exc) from None
    except exceptions.FirebaseError as exc:
        code = {
            "INVALID_ARGUMENT": "FCM_INVALID_MESSAGE",
            "UNAUTHENTICATED": "FCM_AUTH_FAILED",
            "PERMISSION_DENIED": "FCM_PERMISSION_DENIED",
            "UNAVAILABLE": "FCM_UNAVAILABLE",
            "DEADLINE_EXCEEDED": "FCM_TIMEOUT",
        }.get(exc.code, "FCM_SEND_FAILED")
        raise _failure(code, exc) from None
    except ValueError as exc:
        raise _failure("FCM_INVALID_MESSAGE", exc) from None
    except Exception as exc:
        raise _failure("FCM_SEND_FAILED", exc) from None
