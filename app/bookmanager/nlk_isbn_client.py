from __future__ import annotations

import codecs
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from http.client import HTTPException, HTTPMessage, HTTPSConnection
import json
import logging
from time import perf_counter
from urllib.parse import urlencode

from app.bookmanager.nlk_result_format import describe_result_string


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
_DIAGNOSTIC_KEY_LIMIT = 64
_DIAGNOSTIC_RESULT_STRING_LIMIT = 256 * 1024  # Characters, not bytes.
_KNOWN_STATUS_KEYS = {
    "error", "error_code", "errorcode", "error_message", "errormessage", "error_msg",
    "result_code", "resultcode", "result_message", "resultmessage", "result_msg",
    "code", "message", "msg", "status", "status_code", "statuscode", "success",
}
_KNOWN_RESPONSE_KEYS = {
    "page_no", "page_size", "total_count", "totalcount", "docs",
    "data", "items", "results", "response", "result", "header", "body",
} | _KNOWN_STATUS_KEYS
_KNOWN_DOC_KEYS = {
    "ea_isbn", "ea_add_code", "set_isbn", "set_add_code", "set_expression", "set_count",
    "title", "author", "publisher", "edition_stmt", "page", "publish_predate",
    "pre_price", "real_price", "book_tb_cnt", "book_introduction", "book_summary",
    "title_url", "book_tb_cnt_url", "book_introduction_url", "book_summary_url",
    "form", "form_detail", "series_title", "series_no", "vol", "kdc", "ddc",
    "book_size", "subject", "ebook_yn", "cip_yn", "control_no", "publisher_url",
    "input_date", "update_date", "deposit_yn", "bib_yn", "related_isbn",
}
_KNOWN_XML_NAMES = _KNOWN_RESPONSE_KEYS | _KNOWN_DOC_KEYS | {"root", "record", "doc", "item"}


def _safe_keys(value: dict, known_keys: set[str]) -> dict[str, object]:
    # An upstream key can itself contain data or credentials. Keep only known
    # schema names (including case variants) and report the rest as a count.
    keys = []
    for key in value:
        if len(keys) >= _DIAGNOSTIC_KEY_LIMIT:
            break
        if len(key) <= 32 and key.isascii() and key.lower() in known_keys:
            keys.append(key)
    return {"keys": keys, "omitted_key_count": len(value) - len(keys)}


def _field_shape(payload: dict, name: str) -> dict[str, object]:
    return {
        "present": name in payload,
        "type": type(payload[name]).__name__ if name in payload else None,
    }


def _array_shape(value: list, first_item_keys: set[str]) -> dict[str, object]:
    shape: dict[str, object] = {"count": len(value)}
    if value:
        shape["first_item_type"] = type(value[0]).__name__
        if isinstance(value[0], dict):
            shape["first_item"] = _safe_keys(value[0], first_item_keys)
    return shape


def _result_shape(value: object) -> dict[str, object]:
    """Describe the observed RESULT wrapper without feeding it into search parsing."""
    shape: dict[str, object] = {"type": type(value).__name__}
    if isinstance(value, dict):
        shape.update(_safe_keys(value, _KNOWN_RESPONSE_KEYS | _KNOWN_DOC_KEYS))
        shape["total_count"] = _field_shape(value, "TOTAL_COUNT")
        docs = _field_shape(value, "docs")
        rows = value.get("docs")
        if isinstance(rows, list):
            docs.update(_array_shape(rows, _KNOWN_DOC_KEYS))
        shape["docs"] = docs
        shape["status_or_error_keys"] = _safe_keys(value, _KNOWN_STATUS_KEYS)["keys"]
    elif isinstance(value, list):
        shape.update(_array_shape(value, _KNOWN_RESPONSE_KEYS | _KNOWN_DOC_KEYS))
    elif isinstance(value, str):
        shape.update(describe_result_string(
            value, parse_limit=_DIAGNOSTIC_RESULT_STRING_LIMIT, xml_names=_KNOWN_XML_NAMES,
        ))
    return shape


class NlkEncodingTrace:
    """Record timing and allowlisted response structure; never field values."""

    def __init__(self) -> None:
        self._phase: str | None = None
        self._phase_ms: dict[str, float] = {}
        self._data: dict[str, object] = {
            "phase_ms": self._phase_ms, "json_decode_status": "not_attempted",
        }

    @contextmanager
    def measure(self, phase: str) -> Iterator[None]:
        self._phase = phase
        started = perf_counter()
        try:
            yield
        finally:
            self._phase_ms[phase] = round((perf_counter() - started) * 1000, 2)

    def record_failure(
        self, exc: Exception, *, phase: str | None = None, reason: str | None = None,
    ) -> None:
        self._data["failed_phase"] = phase if phase is not None else self._phase
        self._data["exception_type"] = type(exc).__name__
        if reason is not None:
            self._data["failure_reason"] = reason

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

    def record_json_failure(
        self, exc: Exception, *, phase: str, reason: str, attempted: bool = True,
    ) -> None:
        self._data["json_decode_status"] = "failed" if attempted else "not_attempted"
        self.record_failure(exc, phase=phase, reason=reason)

    def record_parsed(self, payload: object) -> None:
        self._data["json_decode_status"] = "succeeded"
        shape: dict[str, object] = {"top_level_type": type(payload).__name__}
        self._data["json_shape"] = shape
        if not isinstance(payload, dict):
            return
        shape["top_level"] = _safe_keys(payload, _KNOWN_RESPONSE_KEYS)
        shape["total_count"] = _field_shape(payload, "TOTAL_COUNT")
        docs = _field_shape(payload, "docs")
        shape["docs"] = docs
        rows = payload.get("docs")
        if isinstance(rows, list):
            docs.update(_array_shape(rows, _KNOWN_DOC_KEYS))
        if "RESULT" in payload:
            shape["result"] = _result_shape(payload["RESULT"])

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
                    error = NlkIsbnError("authentication")
                    if encoding_trace is not None:
                        encoding_trace.record_failure(error, phase="upstream_status", reason="http_auth_rejected")
                    raise error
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
            error = NlkIsbnError(bad_response)
            if encoding_trace is not None:
                encoding_trace.record_json_failure(
                    error, phase="body_validation", reason="body_size_limit_exceeded", attempted=False,
                )
            raise error
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            if encoding_trace is not None:
                encoding_trace.record_json_failure(exc, phase="json_decode", reason="json_loads_failed")
            raise NlkIsbnError(bad_response) from None
        if encoding_trace is not None:
            encoding_trace.record_parsed(payload)
        if not isinstance(payload, dict):
            error = NlkIsbnError(bad_response)
            if encoding_trace is not None:
                encoding_trace.record_failure(
                    error, phase="json_validation", reason="top_level_not_object",
                )
            raise error
        try:
            _check_provider_error(payload)
        except NlkIsbnError as exc:
            if encoding_trace is not None:
                encoding_trace.record_failure(exc, phase="provider_validation", reason="provider_error")
            raise
        if bad_response == "upstream":
            error = NlkIsbnError("upstream")
            if encoding_trace is not None:
                encoding_trace.record_failure(error, phase="upstream_status", reason="http_status_not_success")
            raise error
        return payload
