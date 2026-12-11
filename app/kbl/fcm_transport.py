"""Configure the pinned Firebase SDK's KBL-only synchronous FCM transport."""

from firebase_admin import _http_client
from google.auth.transport.requests import AuthorizedSession
from requests.adapters import HTTPAdapter
from urllib3.util import Retry


_SDK_VERSION = "7.8.0"
_FCM_ORIGIN = "https://fcm.googleapis.com/"
_RETRY_FIELDS = ("total", "connect", "read", "status", "redirect", "other")


class _NoReplaySession(AuthorizedSession):
    def __init__(self, credential, endpoint):
        super().__init__(credential, max_refresh_attempts=0)
        self.endpoint = endpoint
        self.mount(_FCM_ORIGIN, HTTPAdapter(
            pool_connections=100, pool_maxsize=100,
            max_retries=Retry(total=0, connect=0, read=0, status=0, redirect=0, other=0,
                              respect_retry_after_header=False, raise_on_status=False),
        ))

    def request(self, method, url, **kwargs):
        if method.upper() != "POST" or url != self.endpoint or not _verified(self, url):
            raise RuntimeError("FCM_TRANSPORT_UNSAFE")
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def _verified(session, endpoint):
    adapter = session.get_adapter(endpoint)
    retries = adapter.max_retries
    return (
        type(adapter) is HTTPAdapter and isinstance(retries, Retry)
        and all(getattr(retries, attr, None) == 0 for attr in _RETRY_FIELDS)
        and not retries.respect_retry_after_header and not retries.raise_on_status
        and getattr(session, "_max_refresh_attempts", None) == 0
    )


def configure_no_replay_transport(firebase_admin, messaging, app, project_id):
    """Call under the KBL lock, before the first SDK request on this named app."""
    if firebase_admin.__version__ != _SDK_VERSION:
        raise RuntimeError("FCM_SDK_TRANSPORT_VERSION_UNSUPPORTED")
    service = messaging._get_messaging_service(app)
    endpoint = f"{_FCM_ORIGIN}v1/projects/{project_id}/messages:send"
    if service._fcm_url != endpoint or type(service._client) is not _http_client.JsonHttpClient:
        raise RuntimeError("FCM_TRANSPORT_UNSAFE")
    client = service._client
    original = client.session
    if type(original) is _NoReplaySession:
        if original.endpoint != endpoint or not _verified(original, endpoint):
            raise RuntimeError("FCM_TRANSPORT_UNSAFE")
        return
    if type(original) is not AuthorizedSession or client._session is not original:
        raise RuntimeError("FCM_TRANSPORT_UNSAFE")
    session = _NoReplaySession(service._credential, endpoint)
    try:
        session.headers.update(original.headers)
        client._session = session
        if client.session is not session or not _verified(session, endpoint):
            raise RuntimeError("FCM_TRANSPORT_UNSAFE")
    except Exception:
        client._session = original
        session.close()
        raise
    original.close()
