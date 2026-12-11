from collections import Counter
from io import BytesIO
import json
from uuid import uuid4

import firebase_admin
from firebase_admin import credentials, messaging
from google.auth.credentials import AnonymousCredentials
import pytest
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, ProtocolError, ReadTimeoutError
from urllib3.response import HTTPResponse
from urllib3.util import Retry

from app.kbl import fcm


FIRST = "c0123456789abcdefghijk"
SECOND = "d0123456789abcdefghijk"
ENDPOINT = "https://fcm.googleapis.com/v1/projects/kblnoty/messages:send"


class _OfflineCredential(credentials.Base):
    def get_credential(self):
        return AnonymousCredentials()


@pytest.fixture
def app(monkeypatch):
    assert firebase_admin.__version__ == "7.8.0"
    instance = firebase_admin.initialize_app(_OfflineCredential(), {"projectId": "kblnoty"}, name=str(uuid4()))
    monkeypatch.setattr(fcm, "initialize_firebase_app", lambda: instance)
    monkeypatch.setenv("NO_PROXY", "fcm.googleapis.com")
    monkeypatch.setenv("no_proxy", "fcm.googleapis.com")
    monkeypatch.setattr(HTTPSConnection, "connect", lambda self: pytest.fail("unexpected real HTTPS connection"))
    try:
        yield instance
    finally:
        firebase_admin.delete_app(instance)


def _response(status, retry, **headers):
    errors = {429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE", 401: "UNAUTHENTICATED"}
    payload = {"name": "projects/kblnoty/messages/fixture"} if status == 200 else {
        "error": {"status": errors.get(status, "UNKNOWN"), "message": "fixture"},
    }
    body = json.dumps(payload).encode()
    response = HTTPResponse(
        status=status, body=BytesIO(body), preload_content=False,
        headers={"Content-Type": "application/json", "Content-Length": str(len(body)), **headers},
    )
    response.retries = retry
    return response


@pytest.mark.parametrize("outcome", [500, 503, 429, 401, 307, "read_timeout", "response_lost", "connect_timeout"])
def test_real_sdk_adapter_makes_only_one_fcm_post(app, monkeypatch, outcome):
    requests = []

    def exchange(pool, connection, method, url, *, body=None, retries=None, **kwargs):
        requests.append((method, url))
        # Leave the real SDK, requests HTTPAdapter, and urllib3 retry loop in place.
        if len(requests) > 1:
            return _response(200, retries)
        if outcome == "read_timeout":
            raise ReadTimeoutError(pool, url, "fixture timeout")
        if outcome == "response_lost":
            raise ProtocolError("fixture server accepted then dropped response")
        if outcome == "connect_timeout":
            raise ConnectTimeoutError("fixture connection timeout")
        extra = {"Retry-After": "90"} if outcome in (429, 503) else {}
        if outcome == 307:
            extra["Location"] = ENDPOINT
        return _response(outcome, retries, **extra)

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", exchange)
    result = fcm.send_to_installations([FIRST], data={"type": "test"})

    assert requests == [("POST", "/v1/projects/kblnoty/messages:send")]
    assert result.success_count == 0 and result.failure_count == 1
    adapter = messaging._get_messaging_service(app)._client.session.get_adapter(ENDPOINT)
    assert [getattr(adapter.max_retries, attr) for attr in ("total", "connect", "read", "status", "redirect", "other")] == [0] * 6
    assert not adapter.max_retries.respect_retry_after_header
    assert result.failures[0].retry_after_seconds == (90 if outcome == 429 else None)
    if outcome == 429:
        assert result.failures[0].error_code == "FCM_QUOTA_EXCEEDED"


def test_real_sdk_multicast_preserves_failure_index_and_serializes_android_ttl(app, monkeypatch):
    messages = []

    def exchange(pool, connection, method, url, *, body=None, retries=None, **kwargs):
        message = json.loads(body)["message"]
        messages.append(message)
        return _response(200 if message["fid"] == SECOND else 503, retries)

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", exchange)
    payload = {"type": "GAME_ENDED", "game_id": "fixture", "game_date": "2026-12-06", "title": "t", "body": "b"}
    result = fcm.send_to_installations([SECOND, FIRST], data=payload, android_ttl_seconds=31)
    assert (result.success_count, result.failure_count) == (1, 1)
    assert result.failures[0].input_index == 1
    assert Counter(message["fid"] for message in messages) == {FIRST: 1, SECOND: 1}
    assert all(message["android"]["ttl"] == "31s" and message["data"] == payload for message in messages)
    assert all("token" not in message and "notification" not in message for message in messages)


def test_outbox_fcm_fails_closed_if_adapter_is_changed(app, monkeypatch):
    fcm._prepare_fcm_transport(firebase_admin, messaging, app)
    adapter = messaging._get_messaging_service(app)._client.session.get_adapter(ENDPOINT)
    adapter.max_retries = Retry(total=1)
    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", lambda *a, **kw: pytest.fail("must not POST"))
    result = fcm.send_to_installations([FIRST], data={"type": "test"})
    assert result.failures == (fcm.FcmTargetFailure(0, "FCM_TRANSPORT_UNSAFE"),)
