import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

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
        MulticastMessage=Mock(),
        Notification=Mock(),
        send=Mock(return_value="projects/kblnoty/messages/fixture"),
        send_each_for_multicast=Mock(),
        UnregisteredError=FakeUnregisteredError,
        SenderIdMismatchError=FakeSenderIdMismatchError,
        QuotaExceededError=FakeQuotaExceededError,
    )
    exceptions = SimpleNamespace(FirebaseError=FakeFirebaseError)
    monkeypatch.setattr(fcm, "_load_sdk", Mock(return_value=(firebase_admin, credentials, messaging, exceptions)))
    monkeypatch.setattr(fcm, "_prepare_fcm_transport", Mock())  # Real adapter covered separately.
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


def _fid(number: int) -> str:
    return f"c{number:021d}"


def _responses(*errors):
    return SimpleNamespace(responses=[SimpleNamespace(success=error is None, exception=error) for error in errors])


@pytest.mark.parametrize("count", [1, 2, 500, 501])
def test_multicast_uses_fids_and_chunks_at_500(sdk, configured_key, count):
    firebase_admin, _, messaging = sdk
    app = SimpleNamespace(project_id="kblnoty")
    firebase_admin.get_app.return_value = app
    fids = [_fid(i) for i in range(count)]
    messages = [object(), object()]
    messaging.MulticastMessage.side_effect = messages
    chunks = [fids[start:start + 500] for start in range(0, count, 500)]
    messaging.send_each_for_multicast.side_effect = [_responses(*([None] * len(chunk))) for chunk in chunks]
    data = {"type": "GAME_STARTED"}

    result = fcm.send_to_installations(fids, data=data)

    assert result == fcm.FcmMulticastResult(count, count, 0, ())
    assert messaging.MulticastMessage.call_args_list == [
        call(fids=chunk, data=data, notification=None) for chunk in chunks
    ]  # This also rejects passing the deprecated tokens keyword.
    assert messaging.send_each_for_multicast.call_args_list == [call(message, app=app) for message in messages[:len(chunks)]]
    firebase_admin.get_app.assert_called_once()
    messaging.Notification.assert_not_called()
    messaging.send.assert_not_called()


def test_multicast_sdk_message_has_fids_and_no_tokens(monkeypatch, configured_key):
    from firebase_admin import messaging

    app = object()
    monkeypatch.setattr(fcm, "initialize_firebase_app", lambda: app)
    monkeypatch.setattr(fcm, "_prepare_fcm_transport", Mock())
    send = Mock(return_value=_responses(None, None))
    monkeypatch.setattr(messaging, "send_each_for_multicast", send)
    fids = [_fid(1), _fid(2)]

    assert fcm.send_to_installations(fids, "Title", "Body").success_count == 2

    message, = send.call_args.args
    assert message.fids == fids
    assert message.tokens is None
    assert (message.notification.title, message.notification.body) == ("Title", "Body")
    assert send.call_args.kwargs == {"app": app}


def test_multicast_no_targets_does_not_initialize_or_send(monkeypatch):
    load_sdk = Mock()
    monkeypatch.setattr(fcm, "_load_sdk", load_sdk)
    assert fcm.send_to_installations([]) == fcm.FcmMulticastResult(0, 0, 0, ())
    load_sdk.assert_not_called()


@pytest.mark.parametrize("invalid", [None, 1, "", "registered:token", f"{FIXTURE_FID}\n", "a" * 22])
def test_multicast_invalid_fid_rejects_entire_input_before_initialization(sdk, invalid):
    firebase_admin, _, messaging = sdk
    with pytest.raises(fcm.KblFcmError, match="^FCM_INVALID_INSTALLATION_ID$"):
        fcm.send_to_installations([FIXTURE_FID, invalid], data={"type": "test"})
    firebase_admin.get_app.assert_not_called()
    messaging.send_each_for_multicast.assert_not_called()


def test_multicast_rejects_single_string_in_place_of_sequence(sdk):
    _, _, messaging = sdk
    with pytest.raises(fcm.KblFcmError, match="^FCM_INVALID_INSTALLATION_ID$"):
        fcm.send_to_installations(FIXTURE_FID, data={"type": "test"})
    messaging.send_each_for_multicast.assert_not_called()


def test_multicast_keeps_input_order_and_first_index_and_redacts_errors(sdk, configured_key, caplog):
    firebase_admin, _, messaging = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="kblnoty")
    first, second, third = [_fid(i) for i in (3, 1, 2)]
    secret = f"{second} {third} {FIXTURE_CONTENT} private_key_fixture"
    messaging.send_each_for_multicast.return_value = _responses(
        None, FakeUnregisteredError("NOT_FOUND", secret), FakeFirebaseError("UNAVAILABLE", secret),
    )

    result = fcm.send_to_installations([first, first, second, third, second], data={"body": FIXTURE_CONTENT})

    messaging.MulticastMessage.assert_called_once_with(
        fids=[first, second, third], notification=None, data={"body": FIXTURE_CONTENT},
    )
    assert result == fcm.FcmMulticastResult(3, 1, 2, (
        fcm.FcmTargetFailure(2, "FCM_UNREGISTERED"), fcm.FcmTargetFailure(3, "FCM_UNAVAILABLE"),
    ))
    for value in (first, second, third, FIXTURE_CONTENT, "private_key_fixture"):
        assert value not in repr(result)
        assert value not in caplog.text


def test_scoreboard_uses_normal_priority_and_no_notification(sdk, configured_key):
    firebase_admin, _, messaging = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="kblnoty")
    messaging.AndroidConfig = Mock()
    messaging.send_each_for_multicast.return_value = _responses(None)
    data = {"type": "kbl_game_update", "home_score": "0"}
    result = fcm.send_to_installations([_fid(1)], data=data, android_priority="normal", android_ttl_seconds=180)
    assert result.success_count == 1
    messaging.Notification.assert_not_called()
    messaging.AndroidConfig.assert_called_once_with(priority="normal", ttl=180)
    messaging.MulticastMessage.assert_called_once_with(
        fids=[_fid(1)], notification=None, data=data, android=messaging.AndroidConfig.return_value,
    )


def test_multicast_chunk_exception_does_not_skip_next_chunk(sdk, configured_key, caplog):
    firebase_admin, _, messaging = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="kblnoty")
    first = _fid(0)
    fids = [first, first, *[_fid(i) for i in range(1, 501)]]
    messaging.send_each_for_multicast.side_effect = [
        RuntimeError(f"{first} {FIXTURE_CONTENT} private_key_fixture"),
        _responses(FakeQuotaExceededError("RESOURCE_EXHAUSTED", FIXTURE_CONTENT)),
    ]

    result = fcm.send_to_installations(fids, data={"body": FIXTURE_CONTENT})

    assert (result.target_count, result.success_count, result.failure_count) == (501, 0, 501)
    assert result.failures[0] == fcm.FcmTargetFailure(0, "FCM_SEND_FAILED", delivery_unknown=True)
    assert result.failures[499] == fcm.FcmTargetFailure(500, "FCM_SEND_FAILED", delivery_unknown=True)
    assert result.failures[500] == fcm.FcmTargetFailure(501, "FCM_QUOTA_EXCEEDED")
    assert messaging.send_each_for_multicast.call_count == 2
    assert "FCM_SEND_FAILED" in caplog.text
    for value in (first, FIXTURE_CONTENT, "private_key_fixture"):
        assert value not in repr(result)
        assert value not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_multicast_can_report_setup_failure_for_every_unique_target(monkeypatch):
    monkeypatch.setattr(fcm.settings, "KBL_FCM_SERVICE_ACCOUNT_FILE", None)
    assert fcm.send_to_installations([FIXTURE_FID, FIXTURE_FID], data={"type": "test"}) == fcm.FcmMulticastResult(
        1, 0, 1, (fcm.FcmTargetFailure(0, "FCM_NOT_CONFIGURED"),),
    )


def test_multicast_does_not_guess_at_mismatched_providers_responses(sdk, configured_key):
    firebase_admin, _, messaging = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="kblnoty")
    messaging.send_each_for_multicast.return_value = _responses(None)
    assert fcm.send_to_installations([_fid(1), _fid(2)], data={"type": "test"}) == fcm.FcmMulticastResult(
        2, 0, 2, (fcm.FcmTargetFailure(0, "FCM_INVALID_BATCH_RESPONSE", delivery_unknown=True),
                  fcm.FcmTargetFailure(1, "FCM_INVALID_BATCH_RESPONSE", delivery_unknown=True)),
    )


@pytest.mark.parametrize("history,delay", [((), 90), ((object(),), None), (None, None)])
def test_multicast_quota_retry_requires_confirmed_first_attempt_429(sdk, configured_key, history, delay):
    firebase_admin, _, messaging = sdk
    firebase_admin.get_app.return_value = SimpleNamespace(project_id="kblnoty")
    error = FakeQuotaExceededError("RESOURCE_EXHAUSTED", FIXTURE_CONTENT)
    error.http_response = SimpleNamespace(status_code=429, history=[], headers={"Retry-After": "90"},
                                          raw=SimpleNamespace(retries=SimpleNamespace(history=history)))
    messaging.send_each_for_multicast.return_value = _responses(error)
    result = fcm.send_to_installations([FIXTURE_FID], data={"type": "test"})
    assert result.failures == (fcm.FcmTargetFailure(0, "FCM_QUOTA_EXCEEDED", retry_after_seconds=delay),)


def test_nas_compose_exposes_fcm_key_only_to_backend_and_kbl_automation():
    path = Path(__file__).resolve().parents[1] / "docker-compose.nas.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    services = compose["services"]
    backend = services["backend"]
    automation = services["kbl-automation"]
    common_environment = compose["x-app-base"]["environment"]
    common_volumes = compose["x-app-base"]["volumes"]
    credential_variable = "KBL_FCM_SERVICE_ACCOUNT_FILE"
    credential_path = "/run/secrets/kbl-fcm-service-account.json"
    fcm_services = {"backend", "kbl-automation"}
    assert credential_variable not in common_environment
    assert {name for name, service in services.items() if credential_variable in service["environment"]} == fcm_services
    assert backend["environment"] == {
        **common_environment,
        "BOOKMANAGER_COVER_ROOT": "/data/BookManager/covers",
        credential_variable: credential_path,
    }
    assert automation["environment"][credential_variable] == credential_path
    credential_mount = {
        "type": "bind",
        "source": "/volume1/Server/Secrets/KBLFirebase/kbl-fcm-sender.json",
        "target": credential_path,
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    bookmanager_cover_mount = {
        "type": "bind",
        "source": "/volume1/Server/BookManager/covers",
        "target": "/data/BookManager/covers",
        "bind": {"create_host_path": False},
    }
    assert backend["volumes"] == [
        *common_volumes,
        bookmanager_cover_mount,
        credential_mount,
    ]
    assert automation["volumes"] == [credential_mount]
    assert common_volumes == [
        "${PHOTO_PLATFORM_HOST_PATH}:/data/PhotoPlatform",
        "${GOOGLE_VISION_CREDENTIAL_HOST}:/run/secrets/google-vision-service-account.json:ro",
    ]
    assert common_environment["GOOGLE_VISION_CREDENTIAL"] == "/run/secrets/google-vision-service-account.json"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in backend["environment"]
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in automation["environment"]
    for name, service in services.items():
        if name not in fcm_services:
            assert service["volumes"] == common_volumes
