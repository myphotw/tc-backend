import json
from unittest.mock import MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr

from app.bookmanager import catalog_service, data4library_client
from app.bookmanager.catalog_schemas import CatalogSearchQuery
from app.bookmanager.catalog_service import BookCatalogService
from app.bookmanager.data4library_client import Data4LibraryClient
from app.common.config import settings


ISBN = "9788936433598"
OTHER_ISBN = "9788983921987"
NLK_COVER = "https://covers.example/nlk.jpg"
FALLBACK_COVER = "https://covers.example/library.jpg"
TEST_KEY = "fixture-data4library-token"


def _nlk_row(isbn=ISBN, cover=None):
    return {"EA_ISBN": isbn, "TITLE": "Fixture title", "AUTHOR": "Fixture author", "TITLE_URL": cover}


def _detail(isbn=ISBN, cover=FALLBACK_COVER):
    return {"book": {"isbn13": isbn, "bookImageURL": cover, "bookname": "Ignored provider title"}}


@pytest.fixture
def lookup(monkeypatch):
    monkeypatch.setattr(settings, "BOOKMANAGER_NLK_ISBN_API_KEY", SecretStr("fixture-nlk-key"))
    monkeypatch.setattr(settings, "BOOKMANAGER_DATA4LIBRARY_API_KEY", SecretStr(TEST_KEY))
    monkeypatch.delenv("BOOKMANAGER_NLK_ENCODING_DEBUG", raising=False)
    nlk = Mock()
    monkeypatch.setattr(catalog_service, "NlkIsbnClient", Mock(return_value=nlk))
    connection = MagicMock()
    response = connection.getresponse.return_value
    response.__enter__.return_value = response
    response.status = 200
    response.read.return_value = json.dumps({"response": {"detail": [_detail()]}}).encode()
    factory = Mock(return_value=connection)
    monkeypatch.setattr(data4library_client, "HTTPSConnection", factory)
    nlk.search.return_value = {"TOTAL_COUNT": "1", "docs": [_nlk_row()]}
    return nlk, factory, connection, response


def test_existing_nlk_cover_does_not_call_data4library(lookup):
    nlk, factory, _, _ = lookup
    nlk.search.return_value = {"TOTAL_COUNT": "1", "docs": [_nlk_row(cover=NLK_COVER)]}
    result = BookCatalogService().search(CatalogSearchQuery(isbn=ISBN))
    assert result.items[0].cover_url == NLK_COVER
    factory.assert_not_called()


def test_missing_cover_uses_only_matching_isbn_and_preserves_nlk_fields(lookup):
    nlk, factory, connection, _ = lookup
    nlk.search.return_value = {
        "TOTAL_COUNT": "4",
        "docs": [_nlk_row(), _nlk_row(), _nlk_row(cover=NLK_COVER), _nlk_row(OTHER_ISBN)],
    }
    result = BookCatalogService().search(CatalogSearchQuery(isbn=ISBN))

    assert [item.cover_url for item in result.items] == [FALLBACK_COVER, FALLBACK_COVER, NLK_COVER, None]
    assert result.total_count == 4
    assert all(item.title == "Fixture title" and item.author == "Fixture author" for item in result.items)
    factory.assert_called_once_with("data4library.kr", timeout=3)
    connection.set_debuglevel.assert_called_once_with(0)
    connection.request.assert_called_once()
    assert "headers" not in connection.request.call_args.kwargs
    method, target = connection.request.call_args.args
    parsed = urlsplit(target)
    assert method == "GET" and parsed.path == "/api/srchDtlList"
    assert parse_qs(parsed.query) == {
        "authKey": [TEST_KEY], "isbn13": [ISBN], "loaninfoYN": ["N"], "format": ["json"],
    }
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("payload", [
    {"response": {"detail": [_detail(OTHER_ISBN)]}},
    {"response": {"detail": [_detail(cover=None), _detail(cover=" ")]}},
    {"response": {"detail": []}},
    {"response": {"error": "fixture error"}},
    {"response": {"error": "fixture error", "detail": [_detail()]}},
    {"response": {"detail": {"book": {}}}},
    {"response": {"detail": [None, {"book": "invalid"}]}},
    {"unexpected": "response"},
])
def test_no_matching_cover_or_provider_error_returns_nlk_result(lookup, payload):
    _, _, _, response = lookup
    response.read.return_value = json.dumps(payload).encode()
    result = BookCatalogService().search(CatalogSearchQuery(isbn=ISBN))
    assert result.items[0].cover_url is None and result.items[0].title == "Fixture title"


@pytest.mark.parametrize("failure", ["timeout", "network", "http", "invalid_json", "oversized"])
def test_provider_transport_failure_keeps_nlk_result(lookup, failure, caplog):
    _, _, connection, response = lookup
    if failure == "timeout":
        connection.request.side_effect = TimeoutError(TEST_KEY)
    elif failure == "network":
        connection.request.side_effect = ConnectionResetError(TEST_KEY)
    elif failure == "http":
        response.status = 503
    elif failure == "invalid_json":
        response.read.return_value = b"not-json"
    else:
        response.read.return_value = b"x" * (Data4LibraryClient._MAX_BODY_BYTES + 1)
    result = BookCatalogService().search(CatalogSearchQuery(isbn=ISBN))
    assert result.items[0].cover_url is None and result.items[0].title == "Fixture title"
    connection.close.assert_called_once_with()
    assert TEST_KEY not in caplog.text


@pytest.mark.parametrize("key", [None, SecretStr(""), SecretStr("   ")])
def test_missing_provider_key_skips_lookup(lookup, monkeypatch, key):
    _, factory, _, _ = lookup
    monkeypatch.setattr(settings, "BOOKMANAGER_DATA4LIBRARY_API_KEY", key)
    result = BookCatalogService().search(CatalogSearchQuery(isbn=ISBN))
    assert result.items[0].cover_url is None
    factory.assert_not_called()


@pytest.mark.parametrize("query, docs", [
    (CatalogSearchQuery(title="Fixture title"), [_nlk_row()]),
    (CatalogSearchQuery(isbn=ISBN), [_nlk_row(OTHER_ISBN)]),
    (CatalogSearchQuery(isbn=ISBN), [_nlk_row(isbn=None)]),
    (CatalogSearchQuery(isbn=ISBN), []),
])
def test_only_exact_isbn_search_results_are_eligible(lookup, query, docs):
    nlk, factory, _, _ = lookup
    nlk.search.return_value = {"TOTAL_COUNT": str(len(docs)), "docs": docs}
    result = BookCatalogService().search(query)
    assert all(item.cover_url is None for item in result.items)
    factory.assert_not_called()


@pytest.mark.parametrize("url", [
    "javascript:alert(1)",
    "https://user:pass@covers.example/cover.jpg",
    "https://covers.example/cover.jpg?authKey=other",
    "https://covers.example/" + TEST_KEY,
])
def test_untrusted_cover_urls_are_not_returned(lookup, url):
    _, _, _, response = lookup
    response.read.return_value = json.dumps({"response": {"detail": [_detail(cover=url)]}}).encode()
    assert BookCatalogService().search(CatalogSearchQuery(isbn=ISBN)).items[0].cover_url is None
