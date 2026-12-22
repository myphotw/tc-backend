"""Best-effort ISBN cover lookup; never log the credential or response."""

from __future__ import annotations

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit


def _safe_cover_url(value: object, api_key: str) -> str | None:
    if not isinstance(value, str) or not (url := value.strip()):
        return None
    # The upstream URL is returned to clients, so do not expose credentials
    # even if the provider echoes them in a candidate image URL.
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return None
        if any(
            name.casefold() in {"authkey", "auth_key", "cert_key"}
            for name, _ in parse_qsl(parts.query, keep_blank_values=True)
        ):
            return None
        if api_key in url or api_key in unquote(url):
            return None
    except ValueError:
        return None
    return url


def _extract_cover(payload: object, isbn13: str, api_key: str) -> str | None:
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    response = payload.get("response")
    if not isinstance(response, dict) or response.get("error"):
        return None
    details = response.get("detail")
    if not isinstance(details, list):
        return None
    for detail in details:
        book = detail.get("book") if isinstance(detail, dict) else None
        if isinstance(book, dict) and book.get("isbn13") == isbn13:
            if cover_url := _safe_cover_url(book.get("bookImageURL"), api_key):
                return cover_url
    return None


class Data4LibraryClient:
    _HOST = "data4library.kr"
    _PATH = "/api/srchDtlList"
    _TIMEOUT = 3
    _MAX_BODY_BYTES = 2 * 1024 * 1024

    def cover_url(self, api_key: str, isbn13: str) -> str | None:
        query = urlencode({
            "authKey": api_key,
            "isbn13": isbn13,
            "loaninfoYN": "N",
            "format": "json",
        })
        try:
            # HTTPS only, no redirects or retries: authKey belongs to this
            # provider, and an optional cover must not delay the NLK search
            # with repeated external requests.
            with closing(HTTPSConnection(self._HOST, timeout=self._TIMEOUT)) as connection:
                connection.set_debuglevel(0)
                # The provider selects JSON via format=json and rejects an
                # explicit Accept: application/json with HTTP 406.
                connection.request("GET", f"{self._PATH}?{query}")
                with connection.getresponse() as response:
                    if response.status != 200:
                        return None
                    body = response.read(self._MAX_BODY_BYTES + 1)
            if len(body) > self._MAX_BODY_BYTES:
                return None
            return _extract_cover(json.loads(body), isbn13, api_key)
        except (OSError, HTTPException, ValueError, RecursionError):
            # Do not log exception messages or request targets; they can
            # include authKey. Every provider failure is just a missing cover.
            return None
