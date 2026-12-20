"""Lazy Firebase Cloud Messaging for Today's KBL installations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
from math import ceil
from pathlib import Path
import stat
from threading import Lock
from typing import TYPE_CHECKING

from pydantic import TypeAdapter, ValidationError

from app.common.config import settings
from app.kbl.schemas import InstallationId

if TYPE_CHECKING:
    from firebase_admin import App, messaging


logger = logging.getLogger(__name__)
KBL_FIREBASE_PROJECT_ID = "kblnoty"
_APP_NAME = "tc-backend-kbl-fcm"
_APP_LOCK = Lock()
_MAX_MULTICAST_TARGETS = 500
_INSTALLATION_ID = TypeAdapter(InstallationId)


class KblFcmError(RuntimeError):
    """FCM failure with a stable code and no provider payload."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class FcmTargetFailure:
    input_index: int
    error_code: str
    delivery_unknown: bool = False
    retry_after_seconds: int | None = None


@dataclass(frozen=True)
class FcmMulticastResult:
    target_count: int
    success_count: int
    failure_count: int
    failures: tuple[FcmTargetFailure, ...]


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


def _prepare_fcm_transport(firebase_admin, messaging, app) -> None:
    try:
        from app.kbl.fcm_transport import configure_no_replay_transport

        with _APP_LOCK:
            configure_no_replay_transport(firebase_admin, messaging, app, KBL_FIREBASE_PROJECT_ID)
    except Exception as exc:
        raise _failure("FCM_TRANSPORT_UNSAFE", exc) from None


def _message_data(
    title: str | None, body: str | None, data: Mapping[str, str] | None,
) -> dict[str, str] | None:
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
    return payload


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
    payload = _message_data(title, body, data)
    _, _, messaging, _ = _load_sdk()
    try:
        notification = messaging.Notification(title=title, body=body) if title or body else None
        return messaging.Message(fid=installation_id, notification=notification, data=payload)
    except (TypeError, ValueError) as exc:
        raise _failure("FCM_INVALID_MESSAGE", exc) from None


def _send_error_code(error: Exception | None, messaging, exceptions) -> str:
    if isinstance(error, messaging.UnregisteredError):
        return "FCM_UNREGISTERED"
    if isinstance(error, messaging.SenderIdMismatchError):
        return "FCM_SENDER_ID_MISMATCH"
    if isinstance(error, messaging.QuotaExceededError):
        return "FCM_QUOTA_EXCEEDED"
    if isinstance(error, exceptions.FirebaseError):
        return {
            "INVALID_ARGUMENT": "FCM_INVALID_MESSAGE",
            "UNAUTHENTICATED": "FCM_AUTH_FAILED",
            "PERMISSION_DENIED": "FCM_PERMISSION_DENIED",
            "UNAVAILABLE": "FCM_UNAVAILABLE",
            "DEADLINE_EXCEEDED": "FCM_TIMEOUT",
        }.get(error.code, "FCM_SEND_FAILED")
    if isinstance(error, ValueError):
        return "FCM_INVALID_MESSAGE"
    return "FCM_SEND_FAILED"


def is_valid_installation_id(value: str) -> bool:
    try:
        _INSTALLATION_ID.validate_python(value)
    except ValidationError:
        return False
    return True


def _retry_after_confirmed_quota_rejection(error: Exception | None) -> int | None:
    """An explicit first-attempt HTTP 429 is a rejection, not uncertain delivery."""
    response = getattr(error, "http_response", None)
    if response is None or response.status_code != 429 or response.history:
        return None
    history = getattr(getattr(response.raw, "retries", None), "history", None)
    if history != ():
        # The SDK can retry POSTs itself. An earlier attempt may have succeeded.
        return None
    header = response.headers.get("Retry-After", "")
    if not header:
        return 60
    if header.isascii() and header.isdecimal():
        return max(60, int(header) if len(header) <= 9 else 86_400)
    try:
        wait = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return max(60, ceil(wait))


def _target_failure(index, error, messaging, exceptions) -> FcmTargetFailure:
    code = _send_error_code(error, messaging, exceptions)
    quota_error = code == "FCM_QUOTA_EXCEEDED" or (
        isinstance(error, exceptions.FirebaseError) and error.code == "RESOURCE_EXHAUSTED"
    )
    delay = _retry_after_confirmed_quota_rejection(error) if quota_error else None
    if delay is not None:
        code = "FCM_QUOTA_EXCEEDED"
    return FcmTargetFailure(index, code, retry_after_seconds=delay)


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
    firebase_admin, _, messaging, exceptions = _load_sdk()
    _prepare_fcm_transport(firebase_admin, messaging, app)
    try:
        return messaging.send(message, app=app)
    except Exception as exc:
        raise _failure(_send_error_code(exc, messaging, exceptions), exc) from None


def send_to_installations(
    installation_ids: Sequence[str],
    title: str | None = None,
    body: str | None = None,
    data: Mapping[str, str] | None = None,
    *,
    android_ttl_seconds: int | None = None,
    android_priority: str | None = None,
) -> FcmMulticastResult:
    """Send to unique Android FIDs; failures use zero-based first input indices."""
    if not isinstance(installation_ids, Sequence) or isinstance(installation_ids, (str, bytes, bytearray)):
        raise _failure("FCM_INVALID_INSTALLATION_ID")
    first_indices: dict[str, int] = {}
    for index, installation_id in enumerate(installation_ids):
        if not is_valid_installation_id(installation_id):
            raise _failure("FCM_INVALID_INSTALLATION_ID")
        first_indices.setdefault(installation_id, index)
    if not first_indices:
        return FcmMulticastResult(0, 0, 0, ())

    payload = _message_data(title, body, data)
    if android_ttl_seconds is not None and (
        type(android_ttl_seconds) is not int or not 1 <= android_ttl_seconds <= 2_419_200
    ):
        raise _failure("FCM_INVALID_MESSAGE")
    try:
        app = initialize_firebase_app()
        firebase_admin, _, messaging, exceptions = _load_sdk()
        _prepare_fcm_transport(firebase_admin, messaging, app)
    except KblFcmError as exc:
        failures = tuple(FcmTargetFailure(index, exc.code) for index in first_indices.values())
        return FcmMulticastResult(len(first_indices), 0, len(failures), failures)

    targets = list(first_indices.items())
    failures: list[FcmTargetFailure] = []
    for offset in range(0, len(targets), _MAX_MULTICAST_TARGETS):
        batch = targets[offset:offset + _MAX_MULTICAST_TARGETS]
        try:
            notification = messaging.Notification(title=title, body=body) if title or body else None
            android = {}
            if android_ttl_seconds is not None:
                android["ttl"] = android_ttl_seconds
            if android_priority is not None:
                android["priority"] = android_priority
            options = {"android": messaging.AndroidConfig(**android)} if android else {}
            message = messaging.MulticastMessage(
                fids=[fid for fid, _ in batch], notification=notification, data=payload, **options,
            )
            responses = messaging.send_each_for_multicast(message, app=app).responses
        except Exception as exc:
            code = _send_error_code(exc, messaging, exceptions)
        else:
            if isinstance(responses, Sequence) and len(responses) == len(batch):
                failures.extend(
                    _target_failure(index, response.exception, messaging, exceptions)
                    for (_, index), response in zip(batch, responses) if not response.success
                )
                continue
            code = "FCM_INVALID_BATCH_RESPONSE"
        # Report a failed chunk without retrying it or discarding other chunks.
        logger.warning("KBL FCM multicast failure code=%s target_count=%d", code, len(batch))
        failures.extend(FcmTargetFailure(index, code, delivery_unknown=True) for _, index in batch)

    return FcmMulticastResult(len(targets), len(targets) - len(failures), len(failures), tuple(failures))
