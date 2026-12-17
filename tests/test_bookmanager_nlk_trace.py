import json
import logging
from http.client import HTTPMessage
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.bookmanager import nlk_isbn_client, nlk_result_format
from app.bookmanager.catalog_schemas import CatalogSearchQuery
from app.bookmanager.catalog_service import BookCatalogService
from app.common.config import settings


PHASES = ("connect", "send", "response_headers", "response_body")


@pytest.fixture
def transport(monkeypatch):
    connection = MagicMock()
    response = connection.getresponse.return_value
    response.__enter__.return_value = response
    response.status = 200
    response.headers = HTTPMessage()
    response.headers["Content-Type"] = "application/json; charset=UTF-8; key=header-secret"
    response.headers["Set-Cookie"] = "session=cookie-secret"
    response.read.return_value = json.dumps({
        "TOTAL_COUNT": "1",
        "docs": [{"TITLE": "한글 도서명", "AUTHOR": "개인 이름", "PUBLISHER": "출판사"}],
    }).encode("utf-8")

    factory = MagicMock(return_value=connection)
    monkeypatch.setattr(nlk_isbn_client, "HTTPSConnection", factory)
    monkeypatch.setattr(settings, "BOOKMANAGER_NLK_ISBN_API_KEY", SecretStr("test-api-key"))
    return factory, connection, response


def diagnostic(caplog) -> dict:
    record, = [entry for entry in caplog.records if entry.name == nlk_isbn_client.__name__]
    assert record.levelno == logging.WARNING
    prefix = "NLK_ENCODING_DEBUG "
    message = record.getMessage()
    assert message.startswith(prefix)
    for excluded in ("test-api-key", "header-secret", "cookie-secret", "query-marker", "://"):
        assert excluded not in message
    return json.loads(message.removeprefix(prefix))


@pytest.mark.parametrize(("phase", "error", "expected_status", "expected_code"), [
    ("connect", TimeoutError, 504, "BOOKMANAGER_NLK_TIMEOUT"),
    ("send", ConnectionResetError, 502, "BOOKMANAGER_NLK_NETWORK_ERROR"),
    ("response_headers", TimeoutError, 504, "BOOKMANAGER_NLK_TIMEOUT"),
    ("response_body", TimeoutError, 504, "BOOKMANAGER_NLK_TIMEOUT"),
])
def test_nlk_failure_logs_only_safe_metadata(
    monkeypatch, caplog, transport, phase, error, expected_status, expected_code,
):
    factory, connection, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    operations = {
        "connect": connection.connect,
        "send": connection.request,
        "response_headers": connection.getresponse,
        "response_body": response.read,
    }
    operations[phase].side_effect = error("https://example.invalid/?cert_key=test-api-key")

    with pytest.raises(HTTPException) as caught:
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert caught.value.status_code == expected_status
    assert caught.value.detail["code"] == expected_code
    assert factory.call_args.kwargs["timeout"] == 8
    connection.close.assert_called_once_with()
    trace = diagnostic(caplog)
    assert trace["failed_phase"] == phase
    assert trace["exception_type"] == error.__name__
    assert trace["json_decode_status"] == "not_attempted"
    assert tuple(trace["phase_ms"]) == PHASES[:PHASES.index(phase) + 1]
    assert all(elapsed >= 0 for elapsed in trace["phase_ms"].values())
    if phase == "response_body":
        assert trace["status_code"] == 200
        assert trace["content_type"] == "application/json"
        assert trace["charset"] == "utf-8"
    else:
        assert "status_code" not in trace
        assert "content_type" not in trace


@pytest.mark.parametrize("debug", [False, True])
def test_nlk_success_keeps_response_and_does_not_log_bibliographic_fields(
    monkeypatch, caplog, transport, debug,
):
    _, connection, _ = transport
    if debug:
        monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    else:
        monkeypatch.delenv("BOOKMANAGER_NLK_ENCODING_DEBUG", raising=False)

    result = BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert result.items[0].title == "한글 도서명"
    assert result.items[0].author == "개인 이름"
    assert result.items[0].publisher == "출판사"
    if debug:
        trace = diagnostic(caplog)
        assert tuple(trace["phase_ms"]) == PHASES
        assert set(trace) == {
            "phase_ms", "status_code", "content_type", "charset", "body_bom",
            "json_decode_status", "json_shape",
        }
        assert trace["json_decode_status"] == "succeeded"
        assert trace["json_shape"] == {
            "top_level_type": "dict",
            "top_level": {"keys": ["TOTAL_COUNT", "docs"], "omitted_key_count": 0},
            "total_count": {"present": True, "type": "str"},
            "docs": {
                "present": True, "type": "list", "count": 1, "first_item_type": "dict",
                "first_item": {"keys": ["TITLE", "AUTHOR", "PUBLISHER"], "omitted_key_count": 0},
            },
        }
        connection.connect.assert_called_once_with()
    else:
        assert not any("NLK_ENCODING_DEBUG" in entry.getMessage() for entry in caplog.records)
        connection.connect.assert_not_called()


def test_nlk_shape_hides_unknown_keys_and_all_values(monkeypatch, caplog, transport):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    title = " 한글 도서명 "
    response.read.return_value = json.dumps({
        "TOTAL_COUNT": "1",
        "unknown-private-key": "unknown-private-value",
        "docs": [{"TITLE": title, "EA_ISBN": "isbn-not-logged", "private-row-key": "private-row-value"}],
    }).encode("utf-8")

    result = BookCatalogService().search(CatalogSearchQuery(title="query-marker"))
    assert result.items[0].title == title.strip()
    trace = diagnostic(caplog)
    assert trace["json_shape"]["top_level"] == {
        "keys": ["TOTAL_COUNT", "docs"], "omitted_key_count": 1,
    }
    assert trace["json_shape"]["docs"]["first_item"] == {
        "keys": ["TITLE", "EA_ISBN"], "omitted_key_count": 1,
    }
    for undisclosed in (
        title.strip(), "isbn-not-logged", "unknown-private-key", "unknown-private-value",
        "private-row-key", "private-row-value",
    ):
        assert undisclosed not in caplog.text
        assert json.dumps(undisclosed, ensure_ascii=True)[1:-1] not in caplog.text


@pytest.mark.parametrize(("body", "exception_type"), [
    (b'{"docs": [}', "JSONDecodeError"),
    (b'{"docs": ["\xff"]}', "UnicodeDecodeError"),
])
def test_nlk_distinguishes_json_decode_failure(monkeypatch, caplog, transport, body, exception_type):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    response.read.return_value = body

    with pytest.raises(HTTPException) as caught:
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert caught.value.status_code == 502
    assert caught.value.detail["code"] == "BOOKMANAGER_NLK_INVALID_RESPONSE"
    trace = diagnostic(caplog)
    assert trace["json_decode_status"] == "failed"
    assert trace["failed_phase"] == "json_decode"
    assert trace["failure_reason"] == "json_loads_failed"
    assert trace["exception_type"] == exception_type
    assert "json_shape" not in trace


def test_nlk_reports_body_limit_before_json_decode(monkeypatch, caplog, transport):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    monkeypatch.setattr(nlk_isbn_client.NlkIsbnClient, "_MAX_BODY_BYTES", 8)
    response.read.return_value = b'{"docs": []}'

    with pytest.raises(HTTPException) as caught:
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert caught.value.detail["code"] == "BOOKMANAGER_NLK_INVALID_RESPONSE"
    trace = diagnostic(caplog)
    assert trace["json_decode_status"] == "not_attempted"
    assert trace["failed_phase"] == "body_validation"
    assert trace["failure_reason"] == "body_size_limit_exceeded"
    assert trace["exception_type"] == "NlkIsbnError"


@pytest.mark.parametrize("payload", [{"TOTAL_COUNT": 0}, {"TOTAL_COUNT": 0, "docs": None}])
def test_nlk_still_accepts_empty_search_results(monkeypatch, caplog, transport, payload):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    response.read.return_value = json.dumps(payload).encode("utf-8")

    result = BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert result.total_count == 0
    assert result.items == []
    trace = diagnostic(caplog)
    assert trace["json_decode_status"] == "succeeded"
    assert trace["json_shape"]["docs"]["present"] == ("docs" in payload)
    assert "failure_reason" not in trace


@pytest.mark.parametrize(("value", "expected_shape"), [
    (
        {"CODE": "private-error-code", "MESSAGE": "private-message", "private-key": "private-value"},
        {
            "type": "dict", "keys": ["CODE", "MESSAGE"], "omitted_key_count": 1,
            "total_count": {"present": False, "type": None},
            "docs": {"present": False, "type": None},
            "status_or_error_keys": ["CODE", "MESSAGE"],
        },
    ),
    (
        {"TOTAL_COUNT": "1", "docs": [{"TITLE": "private-title"}]},
        {
            "type": "dict", "keys": ["TOTAL_COUNT", "docs"], "omitted_key_count": 0,
            "total_count": {"present": True, "type": "str"},
            "docs": {
                "present": True, "type": "list", "count": 1, "first_item_type": "dict",
                "first_item": {"keys": ["TITLE"], "omitted_key_count": 0},
            },
            "status_or_error_keys": [],
        },
    ),
    (
        [{"TITLE": "private-title"}],
        {
            "type": "list", "count": 1, "first_item_type": "dict",
            "first_item": {"keys": ["TITLE"], "omitted_key_count": 0},
        },
    ),
    (
        '{"TITLE": "private-title"}',
        {
            "type": "str", "string_length": len('{"TITLE": "private-title"}'),
            "first_character_kind": "object_start", "json_parse_status": "succeeded", "format": "json",
        },
    ),
    (
        "private-string",
        {
            "type": "str", "string_length": len("private-string"), "first_character_kind": "letter",
            "json_parse_status": "failed", "exception_type": "JSONDecodeError", "format": "plain_text",
        },
    ),
    (None, {"type": "NoneType"}),
])
def test_nlk_result_diagnostics_do_not_unwrap_or_log_values(
    monkeypatch, caplog, transport, value, expected_shape,
):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    response.read.return_value = json.dumps({"RESULT": value}).encode("utf-8")

    with pytest.raises(HTTPException) as caught:
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert caught.value.status_code == 502
    assert caught.value.detail["code"] == "BOOKMANAGER_NLK_INVALID_RESPONSE"
    trace = diagnostic(caplog)
    assert trace["json_decode_status"] == "succeeded"
    assert trace["failed_phase"] == "catalog_validation"
    assert trace["failure_reason"] == "total_count_missing"
    assert trace["json_shape"]["result"] == expected_shape
    assert "private-" not in caplog.text


def test_nlk_result_string_diagnostic_has_parse_budget(monkeypatch, caplog, transport):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    monkeypatch.setattr(nlk_isbn_client, "_DIAGNOSTIC_RESULT_STRING_LIMIT", 1)
    response.read.return_value = b'{"RESULT": "{}"}'

    with pytest.raises(HTTPException):
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    trace = diagnostic(caplog)
    assert trace["json_shape"]["result"] == {
        "type": "str", "string_length": 2, "first_character_kind": "object_start",
        "json_parse_status": "skipped_size_limit", "format": "not_inspected",
    }
    assert trace["failure_reason"] == "total_count_missing"


@pytest.mark.parametrize(("value", "expected_format", "first_kind", "structure"), [
    (
        ' \ufeff<?xml version="1.0"?><r:RESULT xmlns:r="urn:private-namespace">'
        '<MESSAGE>private-value</MESSAGE><private-tag/><docs><TITLE>private-title</TITLE></docs></r:RESULT> ',
        "xml", "markup_start",
        {"xml": {
            "parse_status": "succeeded", "root": "RESULT", "root_name_omitted": False,
            "direct_child_names": ["MESSAGE", "docs"], "direct_child_count": 3, "omitted_child_count": 1,
        }},
    ),
    (
        "<private-root><CODE/></private-root>", "xml", "markup_start",
        {"xml": {
            "parse_status": "succeeded", "root": None, "root_name_omitted": True,
            "direct_child_names": ["CODE"], "direct_child_count": 1, "omitted_child_count": 0,
        }},
    ),
    (
        "<!DOCTYPE root [<!ENTITY x 'private-entity'>]><root>&x;</root>", "xml_like", "markup_start",
        {"xml": {"parse_status": "skipped_doctype", "exception_type": "_XmlDoctypeBlocked"}},
    ),
    (
        "<RESULT><docs></RESULT>", "xml_like", "markup_start",
        {"xml": {"parse_status": "failed", "exception_type": "ExpatError"}},
    ),
    (
        " <!--private-comment--><!DOCTYPE html><html><head><title>503 private-title</title></head></html>",
        "html", "markup_start",
        {"html": {
            "parse_status": "succeeded", "document_kind": "document", "doctype": "html",
            "title": {"present": True, "category": "http_5xx_hint"},
        }},
    ),
    (
        "<title>private-title</title>", "html_like", "markup_start",
        {"html": {
            "parse_status": "succeeded", "document_kind": "fragment", "doctype": "absent",
            "title": {"present": True, "category": "unclassified"},
        }},
    ),
    (" \n{private-value} ", "json_like", "object_start", {}),
    (" \t ", "empty", "empty", {}),
])
def test_nlk_result_string_classifies_structure_without_logging_content(
    monkeypatch, caplog, transport, value, expected_format, first_kind, structure,
):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    response.read.return_value = json.dumps({"RESULT": value}).encode("utf-8")

    with pytest.raises(HTTPException) as caught:
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert caught.value.detail["code"] == "BOOKMANAGER_NLK_INVALID_RESPONSE"
    trace = diagnostic(caplog)
    assert trace["failure_reason"] == "total_count_missing"
    assert trace["json_shape"]["result"] == {
        "type": "str", "string_length": len(value), "first_character_kind": first_kind,
        "json_parse_status": "failed", "exception_type": "JSONDecodeError",
        "format": expected_format, **structure,
    }
    assert "private-" not in caplog.text


def test_nlk_result_html_parser_failure_records_class_only(monkeypatch, caplog, transport):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    response.read.return_value = b'{"RESULT": "<html>private-value</html>"}'
    feed = nlk_result_format._HtmlProbe.feed

    def fail_after_opening_tag(parser, _text):
        feed(parser, "<html>")
        raise ValueError("private-exception-detail")

    monkeypatch.setattr(nlk_result_format._HtmlProbe, "feed", fail_after_opening_tag)
    with pytest.raises(HTTPException):
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    trace = diagnostic(caplog)
    assert trace["json_shape"]["result"]["html"]["parse_status"] == "failed"
    assert trace["json_shape"]["result"]["html"]["exception_type"] == "ValueError"
    assert "private-" not in caplog.text


@pytest.mark.parametrize(("payload", "phase", "reason"), [
    ([], "json_validation", "top_level_not_object"),
    ({"docs": []}, "catalog_validation", "total_count_missing"),
    ({"TOTAL_COUNT": True, "docs": []}, "catalog_validation", "total_count_invalid_type"),
    ({"TOTAL_COUNT": "NaN", "docs": []}, "catalog_validation", "total_count_invalid_format"),
    ({"TOTAL_COUNT": -1, "docs": []}, "catalog_validation", "total_count_negative"),
    ({"TOTAL_COUNT": 1}, "catalog_validation", "docs_missing"),
    ({"TOTAL_COUNT": 1, "docs": None}, "catalog_validation", "docs_not_array"),
    ({"TOTAL_COUNT": 1, "docs": {}}, "catalog_validation", "docs_not_array"),
    ({"TOTAL_COUNT": 1, "docs": [{}, {}]}, "catalog_validation", "docs_count_exceeds_total"),
    ({"TOTAL_COUNT": 21, "docs": [{}] * 21}, "catalog_validation", "docs_count_exceeds_page_size"),
    ({"TOTAL_COUNT": 1, "docs": [None]}, "catalog_validation", "docs_item_not_object"),
    ({"TOTAL_COUNT": 1, "docs": []}, "catalog_validation", "docs_empty_for_in_range_page"),
])
def test_nlk_validation_reports_first_rejected_rule(monkeypatch, caplog, transport, payload, phase, reason):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    response.read.return_value = json.dumps(payload).encode("utf-8")

    with pytest.raises(HTTPException) as caught:
        BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert caught.value.status_code == 502
    assert caught.value.detail["code"] == "BOOKMANAGER_NLK_INVALID_RESPONSE"
    trace = diagnostic(caplog)
    assert trace["json_decode_status"] == "succeeded"
    assert trace["failure_reason"] == reason
    assert trace["failed_phase"] == phase
    assert trace["exception_type"] == "NlkIsbnError"
    shape = trace["json_shape"]
    assert shape["top_level_type"] == type(payload).__name__
    if isinstance(payload, dict):
        for key, label in (("TOTAL_COUNT", "total_count"), ("docs", "docs")):
            assert shape[label]["present"] == (key in payload)
            assert shape[label]["type"] == (type(payload[key]).__name__ if key in payload else None)
        if isinstance(payload.get("docs"), list):
            assert shape["docs"]["count"] == len(payload["docs"])
