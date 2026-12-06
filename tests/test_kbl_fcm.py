import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app.kbl import fcm


FIXTURE_FID = "c0123456789abcdefghijk"
FIXTURE_CONTENT = "fixture content"


class FakeFirebaseError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class FakeUnregisteredError(FakeFirebaseError):
    pass


class FakeSenderIdMismatchError(FakeFirebaseError):
    pass


class FakeQuotaExceededError(FakeFirebaseError):
    pass


@pytest.fixture
def sdk(monkeypatch):
    firebase_admin = Mock()
    credentials = Mock()
    messaging = SimpleNamespace(
        Message=Mock(),
        Notification=Mock(),
        send=Mock(return_value="projects/kblnoty/messages/fixture"),
        UnregisteredError=FakeUnregisteredError,
        SenderIdMismatchError=FakeSenderIdMismatchError,
        QuotaExceededError=FakeQuotaExceededError,
    )
    exceptions = SimpleNamespace(FirebaseError=FakeFirebaseError)
    monkeypatch.setattr(fcm, "_load_sdk", Mock(return_value=(firebase_admin, credentials, messaging, exceptions)))
    return firebase_admin, credentials, messaging


@pytest.fixture
def configured_key(monkeypatch, tmp_path):
    # Only file existence is real. The SDK certificate loader is mocked.
    path = tmp_path / "test-only.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(fcm.settings, "KBL_FCM_SERVICE_ACCOUNT_FILE", str(path))
    return path


def test_initializes_project_app_once_with_explicit_certificate(sdk, configured_key):
    firebase_admin, credentials, _ = sdk
    credential = SimpleNamespace(project_id="kblnoty")
    app = SimpleNamespace(project_id="kblnoty")
    credentials.Certificate.return_value = credential
    firebase_admin.get_app.side_effect = [ValueError("not initialized"), app]
    firebase_admin.initialize_app.return_value = app

    assert fcm.initialize_firebase_app() is app
    assert fcm.initialize_firebase_app() is app

    credentials.Certificate.assert_called_once_with(str(configured_key))
    firebase_admin.initialize_app.assert_called_once_with(
        credential, options={"projectId": "kblnoty", "httpTimeout": 10},
        name="tc-backend-kbl-fcm",
    )
    assert firebase_admin.get_app.call_count == 2


@pytest.mark.parametrize("value", [None, "", "  "])
def test_missing_configuration_is_only_reported_at_send_time(monkeypatch, value):
    monkeypatch.setattr(fcm.settings, "KBL_FCM_SERVICE_ACCOUNT_FILE", value)
    load_sdk = Mock(side_effect=AssertionError("must not load SDK without configuration"))
    monkeypatch.setattr(fcm, "_load_sdk", load_sdk)
    with pytest.raises(fcm.KblFcmError, match="^FCM_NOT_CONFIGURED$"):
        fcm.send_to_installation(installation_id=FIXTURE_FID, data={"type": "test"})
    load_sdk.assert_not_called()


@pytest.mark.parametrize("is_directory,code", [
    (False, "FCM_CREDENTIAL_NOT_FOUND"),
    (True, "FCM_CREDENTIAL_NOT_FILE"),
])
def test_rejects_missing_file_or_directory_before_sdk(monkeypatch, tmp_path, is_directory, code):
    path = tmp_path if is_directory else tmp_path / "missing.json"
    monkeypatch.setattr(fcm.settings, "KBL_FCM_SERVICE_ACCOUNT_FILE", str(path))
    load_sdk = Mock()
    monkeypatch.setattr(fcm, "_load_sdk", load_sdk)
    with pytest.raises(fcm.KblFcmError, match=f"^{code}$"):
        fcm.initialize_firebase_app()
    load_sdk.assert_not_called()


def test_invalid_certificate_is_not_logged_or_exposed(sdk, configured_key, caplog):
    firebase_admin, credentials, _ = sdk
    firebase_admin.get_app.side_effect = ValueError("not initialized")
    credentials.Certificate.side_effect = ValueError("fixture private key and path")
    with pytest.raises(fcm.KblFcmError, match="^FCM_INVALID_CREDENTIAL$") as failure:
        fcm.initialize_firebase_app()

    firebase_admin.initialize_app.assert_not_called()
    assert "code=FCM_INVALID_CREDENTIAL exception_type=ValueError" in caplog.text
    assert "fixture private key and path" not in caplog.text
    assert str(configured_key) not in caplog.text
    assert failure.value.__suppress_context__


def test_rejects_certificate_for_another_firebase_project(sdk, configured_key):
    firebase_admin, credentials, _ = sdk
    firebase_admin.get_app.side_effect = ValueError("not initialized")
    credentials.Certificate.return_value = SimpleNamespace(project_id="other-project")

    with pytest.raises(fcm.KblFcmError, match="^FCM_PROJECT_MISMATCH$"):
        fcm.initialize_firebase_app()
    firebase_admin.initialize_app.assert_not_called()


def test_rejects_existing_named_app_for_another_project(sdk, configured_key):
    firebase_admin, credentials, _ = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="other-project")
    with pytest.raises(fcm.KblFcmError, match="^FCM_PROJECT_MISMATCH$"):
        fcm.initialize_firebase_app()
    credentials.Certificate.assert_not_called()
    firebase_admin.initialize_app.assert_not_called()


def test_builds_notification_and_data_only_messages_without_initializing_app(sdk):
    firebase_admin, _, messaging = sdk
    payload = {"game_id": "fixture-game"}
    assert fcm.build_message(
        installation_id=FIXTURE_FID, title="Fixture title", body="Fixture body", data=payload,
    ) is messaging.Message.return_value
    messaging.Notification.assert_called_once_with(title="Fixture title", body="Fixture body")
    messaging.Message.assert_called_once_with(
        fid=FIXTURE_FID, notification=messaging.Notification.return_value, data=payload,
    )
    messaging.Message.reset_mock()
    fcm.build_message(FIXTURE_FID, data=payload)
    messaging.Message.assert_called_once_with(fid=FIXTURE_FID, notification=None, data=payload)
    assert messaging.Notification.call_count == 1
    firebase_admin.get_app.assert_not_called()
    messaging.send.assert_not_called()


def test_sdk_message_serializes_fid_without_token():
    # Exercises the pinned SDK's actual message class without credentials or network.
    message = fcm.build_message(installation_id=FIXTURE_FID, data={"type": "test"})
    assert message.fid == FIXTURE_FID
    assert message.token is None
    assert json.loads(str(message)) == {"fid": FIXTURE_FID, "data": {"type": "test"}}


@pytest.mark.parametrize("installation_id", [None, 123, "", "  ", " fid", "fid ", "fi\td", "fid\x00"])
def test_rejects_invalid_fid_before_building_message(sdk, installation_id):
    _, _, messaging = sdk
    with pytest.raises(fcm.KblFcmError, match="^FCM_INVALID_INSTALLATION_ID$"):
        fcm.build_message(installation_id=installation_id, data={"type": "test"})
    messaging.Message.assert_not_called()
    messaging.send.assert_not_called()


@pytest.mark.parametrize("data", [{"score": 3}, {}])
def test_rejects_empty_or_non_string_message_values(sdk, data):
    _, _, messaging = sdk
    with pytest.raises(fcm.KblFcmError, match="^FCM_INVALID_MESSAGE$"):
        fcm.build_message(FIXTURE_FID, data=data)
    messaging.Message.assert_not_called()
    messaging.send.assert_not_called()


def test_send_to_installation_uses_named_app_and_returns_message_id(sdk, configured_key):
    firebase_admin, _, messaging = sdk
    app = SimpleNamespace(project_id="kblnoty")
    firebase_admin.get_app.return_value = app
    assert fcm.send_to_installation(
        installation_id=FIXTURE_FID, data={"type": "test"},
    ) == "projects/kblnoty/messages/fixture"
    messaging.Message.assert_called_once_with(fid=FIXTURE_FID, notification=None, data={"type": "test"})
    messaging.send.assert_called_once_with(messaging.Message.return_value, app=app)


@pytest.mark.parametrize("error,code", [
    (FakeUnregisteredError("NOT_FOUND", f"{FIXTURE_FID} and {FIXTURE_CONTENT}"), "FCM_UNREGISTERED"),
    (FakeFirebaseError("PERMISSION_DENIED", f"{FIXTURE_FID} and {FIXTURE_CONTENT}"), "FCM_PERMISSION_DENIED"),
    (RuntimeError(f"{FIXTURE_FID} and {FIXTURE_CONTENT}"), "FCM_SEND_FAILED"),
])
def test_send_exceptions_are_sanitized(sdk, configured_key, caplog, error, code):
    firebase_admin, _, messaging = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="kblnoty")
    messaging.send.side_effect = error
    with pytest.raises(fcm.KblFcmError, match=f"^{code}$") as failure:
        fcm.send_to_installation(installation_id=FIXTURE_FID, title=FIXTURE_CONTENT)
    messaging.send.assert_called_once_with(
        messaging.Message.return_value, app=firebase_admin.get_app.return_value,
    )
    assert f"code={code} exception_type={type(error).__name__}" in caplog.text
    for value in (FIXTURE_FID, FIXTURE_CONTENT):
        assert value not in caplog.text
        assert value not in str(failure.value)
    assert all(record.exc_info is None for record in caplog.records)
    assert failure.value.__suppress_context__


def test_nas_compose_exposes_fcm_key_only_to_backend():
    path = Path(__file__).resolve().parents[1] / "docker-compose.nas.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    services = compose["services"]
    backend = services["backend"]
    common_environment = compose["x-app-base"]["environment"]
    common_volumes = compose["x-app-base"]["volumes"]
    assert backend["environment"] == {
        **common_environment,
        "KBL_FCM_SERVICE_ACCOUNT_FILE": "/run/secrets/kbl-fcm-service-account.json",
    }
    assert backend["volumes"] == [*common_volumes, {
        "type": "bind",
        "source": "/volume1/Server/Secrets/KBLFirebase/kbl-fcm-sender.json",
        "target": "/run/secrets/kbl-fcm-service-account.json",
        "read_only": True,
        "bind": {"create_host_path": False},
    }]
    assert common_volumes == [
        "${PHOTO_PLATFORM_HOST_PATH}:/data/PhotoPlatform",
        "${GOOGLE_VISION_CREDENTIAL_HOST}:/run/secrets/google-vision-service-account.json:ro",
    ]
    assert common_environment["GOOGLE_VISION_CREDENTIAL"] == "/run/secrets/google-vision-service-account.json"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in backend["environment"]
    for name, service in services.items():
        if name != "backend":
            assert "KBL_FCM_SERVICE_ACCOUNT_FILE" not in service["environment"]
            assert service["volumes"] == common_volumes
