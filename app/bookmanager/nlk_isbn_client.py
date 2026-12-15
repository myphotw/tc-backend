from __future__ import annotations

import codecs
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from http.client import HTTPException, HTTPMessage, HTTPSConnection
from itertools import islice
import json
import logging
from time import perf_counter
from urllib.parse import urlencode


logger = logging.getLogger(__name__)
_KNOWN_MEDIA_TYPES = {
    "application/json", "application/problem+json", "application/xml",
    "application/xhtml+xml", "application/octet-stream",
    "text/json", "text/xml", "text/html", "text/plain",
}
_KNOWN_CHARSETS = {
    "ascii", "us-ascii", "utf-8", "utf8", "utf-16", "utf-16be", "utf-16le",
    "utf-32", "utf-32be", "utf-32le", "cp949", "windows-949", "euc-kr",
    "iso-8859-1", "windows-1252",
}
_BODY_BOMS = (
    (codecs.BOM_UTF32_BE, "UTF-32BE"),
    (codecs.BOM_UTF32_LE, "UTF-32LE"),
    (codecs.BOM_UTF16_BE, "UTF-16BE"),
    (codecs.BOM_UTF16_LE, "UTF-16LE"),
    (codecs.BOM_UTF8, "UTF-8"),
)
_DIAGNOSTIC_ROW_LIMIT = 50


def _character_counts(value: object) -> dict[str, int] | None:
    if not isinstance(value, str):
        return None
    counts = {
        "length": len(value),
        "hangul_syllables": 0,
        "hangul_jamo": 0,
        "ascii": 0,
        "latin_1_supplement": 0,
        "other": 0,
    }
    for character in value:
        codepoint = ord(character)
        if 0xAC00 <= codepoint <= 0xD7A3:
            counts["hangul_syllables"] += 1
        elif 0x1100 <= codepoint <= 0x11FF or 0x3130 <= codepoint <= 0x318F:
            counts["hangul_jamo"] += 1
        elif codepoint <= 0x007F:
            counts["ascii"] += 1
        elif codepoint <= 0x00FF:
            counts["latin_1_supplement"] += 1
        else:
            counts["other"] += 1
    return counts


def _field_counts(title: object, author: object, publisher: object) -> dict[str, dict[str, int] | None]:
    return {
        "TITLE": _character_counts(title),
        "AUTHOR": _character_counts(author),
        "PUBLISHER": _character_counts(publisher),
    }


class NlkEncodingTrace:
    """Record timing, allowlisted metadata and character counts; never text."""

    def __init__(self) -> None:
        self._phase: str | None = None
        self._phase_ms: dict[str, float] = {}
        self._data: dict[str, object] = {"phase_ms": self._phase_ms}

    @contextmanager
    def measure(self, phase: str) -> Iterator[None]:
        self._phase = phase
        started = perf_counter()
        try:
            yield
        finally:
            self._phase_ms[phase] = round((perf_counter() - started) * 1000, 2)

    def record_failure(self, exc: Exception) -> None:
        self._data["failed_phase"] = self._phase
        self._data["exception_type"] = type(exc).__name__

    def record_headers(self, status: int, headers: HTTPMessage) -> None:
        self._data["status_code"] = status
        content_type = headers.get("Content-Type")
        if content_type is not None:
            # Do not log arbitrary header text or parameters supplied by the server.
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type in _KNOWN_MEDIA_TYPES:
                self._data["content_type"] = media_type
            charset = headers.get_content_charset()
            if charset in _KNOWN_CHARSETS:
                self._data["charset"] = charset

    def record_body_encoding(self, body: bytes) -> None:
        self._data["body_bom"] = next(
            (name for prefix, name in _BODY_BOMS if body.startswith(prefix)), "none",
        )

    def record_parsed(self, payload: object) -> None:
        rows = payload.get("docs") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            # The page cap bounds diagnostics even for a malformed upstream result.
            self._data["parsed"] = [
                _field_counts(row.get("TITLE"), row.get("AUTHOR"), row.get("PUBLISHER"))
                if isinstance(row, dict) else None
                for row in rows[:_DIAGNOSTIC_ROW_LIMIT]
            ]

    def record_mapped(self, rows: Iterable[tuple[str | None, str | None, str | None]]) -> None:
        self._data["mapped"] = [_field_counts(*row) for row in islice(rows, _DIAGNOSTIC_ROW_LIMIT)]

    def emit(self) -> None:
        logger.warning("NLK_ENCODING_DEBUG %s", json.dumps(self._data, ensure_ascii=True))


class NlkIsbnError(Exception):
    """Only the local error kind is retained; upstream URLs can contain keys."""


def _check_provider_error(payload: dict) -> None:
    fields = {key.replace("_", "").lower(): value for key, value in payload.items()}
    error = fields.get("error")
    if isinstance(error, dict):
        fields.update({key.replace("_", "").lower(): value for key, value in error.items()})
    code = next(
        (fields[key] for key in ("errorcode", "resultcode", "code") if key in fields),
        error,
    )
    if isinstance(code, (str, int)) and str(code).strip() in {"010", "011", "10", "11"}:
        raise NlkIsbnError("authentication")
    if code is not None:
        raise NlkIsbnError("upstream")


class NlkIsbnClient:
    _HOST = "www.nl.go.kr"
    _PATH = "/seoji/SearchApi.do"
    _TIMEOUT = 8
    _MAX_BODY_BYTES = 4 * 1024 * 1024

    def search(
        self,
        api_key: str,
        params: dict[str, str],
        *,
        encoding_trace: NlkEncodingTrace | None = None,
    ) -> dict:
        query = urlencode({**params, "cert_key": api_key, "result_style": "json"})
        connection = HTTPSConnection(self._HOST, timeout=self._TIMEOUT)
        # The API takes the key in its query string. Do not use a transport
        # that logs request targets at DEBUG or follows redirects with the key.
        connection.set_debuglevel(0)
        measure = encoding_trace.measure if encoding_trace is not None else nullcontext
        try:
            if encoding_trace is not None:
                # Normally request() connects lazily. Make this phase explicit
                # only for diagnostics, without changing the socket timeout.
                with measure("connect"):
                    connection.connect()
            with measure("send"):
                connection.request(
                    "GET", f"{self._PATH}?{query}", headers={"Accept": "application/json"},
                )
            with measure("response_headers"):
                response = connection.getresponse()
            with response:
                status = response.status
                if encoding_trace is not None:
                    encoding_trace.record_headers(status, response.headers)
                if status in (401, 403):
                    raise NlkIsbnError("authentication")
                with measure("response_body"):
                    body = response.read(self._MAX_BODY_BYTES + 1)
                if encoding_trace is not None:
                    encoding_trace.record_body_encoding(body)
        except TimeoutError as exc:
            if encoding_trace is not None:
                encoding_trace.record_failure(exc)
            raise NlkIsbnError("timeout") from None
        except (OSError, HTTPException) as exc:
            if encoding_trace is not None:
                encoding_trace.record_failure(exc)
            raise NlkIsbnError("network") from None
        finally:
            connection.close()

        bad_response = "response" if 200 <= status < 300 else "upstream"
        if len(body) > self._MAX_BODY_BYTES:
            raise NlkIsbnError(bad_response)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise NlkIsbnError(bad_response) from None
        if encoding_trace is not None:
            encoding_trace.record_parsed(payload)
        if not isinstance(payload, dict):
            raise NlkIsbnError(bad_response)
        _check_provider_error(payload)
        if bad_response == "upstream":
            raise NlkIsbnError("upstream")
        return payload
