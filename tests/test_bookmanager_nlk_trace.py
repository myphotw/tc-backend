import json
import logging
from http.client import HTTPMessage
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.bookmanager import nlk_isbn_client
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
            "parsed", "mapped",
        }
        assert trace["parsed"] == trace["mapped"]
        connection.connect.assert_called_once_with()
    else:
        assert not any("NLK_ENCODING_DEBUG" in entry.getMessage() for entry in caplog.records)
        connection.connect.assert_not_called()


def test_nlk_character_counts_show_mapping_trim_without_logging_text(monkeypatch, caplog, transport):
    _, _, response = transport
    monkeypatch.setenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "true")
    title = (
        " \u007f\u0080\u00ff\u0100\u10ff\u1100\u11ff\u1200\u312f"
        "\u3130\u318f\u3190\uabff\uac00\ud7a3\ud7a4\U0001F4DA "
    )
    publisher = "ì±Ü"
    response.read.return_value = json.dumps({
        "TOTAL_COUNT": "2",
        "docs": [
            {"TITLE": title, "AUTHOR": "", "PUBLISHER": publisher, "EA_ISBN": "isbn-not-logged"},
            {"TITLE": None, "AUTHOR": "test-api-key"},
        ],
    }).encode("utf-8")

    result = BookCatalogService().search(CatalogSearchQuery(title="query-marker"))

    assert result.items[0].title == title.strip()
    assert result.items[0].author is None
    assert result.items[0].publisher == publisher
    trace = diagnostic(caplog)
    parsed, mapped = trace["parsed"], trace["mapped"]
    assert len(parsed) == len(mapped) == 2
    assert parsed[0]["TITLE"] == {
        "length": 19, "hangul_syllables": 2, "hangul_jamo": 4,
        "ascii": 3, "latin_1_supplement": 2, "other": 8,
    }
    assert mapped[0]["TITLE"] == {**parsed[0]["TITLE"], "length": 17, "ascii": 1}
    assert all(count == 0 for count in parsed[0]["AUTHOR"].values())
    assert mapped[0]["AUTHOR"] is None
    assert parsed[0]["PUBLISHER"] == mapped[0]["PUBLISHER"] == {
        "length": 3, "hangul_syllables": 0, "hangul_jamo": 0,
        "ascii": 0, "latin_1_supplement": 3, "other": 0,
    }
    assert parsed[1]["TITLE"] is mapped[1]["TITLE"] is None
    assert parsed[1]["PUBLISHER"] is mapped[1]["PUBLISHER"] is None
    assert parsed[1]["AUTHOR"]["ascii"] == len("test-api-key")
    assert "isbn-not-logged" not in caplog.text
    assert json.dumps(publisher, ensure_ascii=True) not in caplog.text
