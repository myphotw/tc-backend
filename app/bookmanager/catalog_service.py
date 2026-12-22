from __future__ import annotations

import os
from urllib.parse import parse_qsl, urlsplit

from fastapi import HTTPException

from app.bookmanager.catalog_schemas import (
    CatalogSearchItem, CatalogSearchQuery, CatalogSearchResponse,
)
from app.bookmanager.data4library_client import Data4LibraryClient
from app.bookmanager.nlk_isbn_client import NlkEncodingTrace, NlkIsbnClient, NlkIsbnError
from app.common.config import settings


_TEXT_FIELDS = {
    "isbn": "EA_ISBN",
    "title": "TITLE",
    "author": "AUTHOR",
    "publisher": "PUBLISHER",
    "edition": "EDITION_STMT",
    "pages": "PAGE",
    "planned_publication_date": "PUBLISH_PREDATE",
    "planned_price": "PRE_PRICE",
    "revised_price": "REAL_PRICE",
    "table_of_contents": "BOOK_TB_CNT",
    "description": "BOOK_INTRODUCTION",
    "review": "BOOK_SUMMARY",
    "publication_form": "FORM",
    "publication_form_detail": "FORM_DETAIL",
    "series_title": "SERIES_TITLE",
    "volume": "VOL",
}
_URL_FIELDS = {
    "cover_url": "TITLE_URL",
    "table_of_contents_url": "BOOK_TB_CNT_URL",
    "description_url": "BOOK_INTRODUCTION_URL",
    "review_url": "BOOK_SUMMARY_URL",
}
_ERRORS = {
    "authentication": (502, "BOOKMANAGER_NLK_AUTH_FAILED", "The library rejected its API credentials."),
    "upstream": (502, "BOOKMANAGER_NLK_UPSTREAM_ERROR", "The library could not complete the search."),
    "response": (502, "BOOKMANAGER_NLK_INVALID_RESPONSE", "The library returned an invalid response."),
    "network": (502, "BOOKMANAGER_NLK_NETWORK_ERROR", "The backend could not reach the library."),
    "timeout": (504, "BOOKMANAGER_NLK_TIMEOUT", "The library did not respond in time."),
}


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _public_url(value: object) -> str | None:
    url = _text(value)
    if url is None:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return None
        if any(name.lower() == "cert_key" for name, _ in parse_qsl(parts.query, keep_blank_values=True)):
            return None
    except ValueError:
        return None
    return url


def _response_error(trace: NlkEncodingTrace | None, reason: str) -> NlkIsbnError:
    error = NlkIsbnError("response")
    if trace is not None:
        trace.record_failure(error, phase="catalog_validation", reason=reason)
    return error


def _map_response(
    payload: dict, query: CatalogSearchQuery, *, trace: NlkEncodingTrace | None = None,
) -> CatalogSearchResponse:
    total = payload.get("TOTAL_COUNT")
    raw_total = total.strip() if isinstance(total, str) else ""
    if type(total) is int:
        total_count = total
    elif len(raw_total) <= 12 and raw_total.isascii() and raw_total.isdigit():
        total_count = int(raw_total)
    elif "TOTAL_COUNT" not in payload:
        raise _response_error(trace, "total_count_missing")
    elif isinstance(total, str):
        raise _response_error(trace, "total_count_invalid_format")
    else:
        raise _response_error(trace, "total_count_invalid_type")

    rows = payload.get("docs")
    if rows is None and total_count == 0:
        rows = []
    if total_count < 0:
        raise _response_error(trace, "total_count_negative")
    if not isinstance(rows, list):
        reason = "docs_missing" if "docs" not in payload else "docs_not_array"
        raise _response_error(trace, reason)
    if len(rows) > min(query.page_size, total_count):
        reason = "docs_count_exceeds_page_size" if len(rows) > query.page_size else "docs_count_exceeds_total"
        raise _response_error(trace, reason)
    if any(not isinstance(row, dict) for row in rows):
        raise _response_error(trace, "docs_item_not_object")
    if not rows and (query.page - 1) * query.page_size < total_count:
        raise _response_error(trace, "docs_empty_for_in_range_page")

    return CatalogSearchResponse(
        page=query.page,
        page_size=query.page_size,
        total_count=total_count,
        items=[
            CatalogSearchItem(
                **{name: _text(row.get(key)) for name, key in _TEXT_FIELDS.items()},
                **{name: _public_url(row.get(key)) for name, key in _URL_FIELDS.items()},
            )
            for row in rows
        ],
    )


class BookCatalogService:
    def search(self, query: CatalogSearchQuery) -> CatalogSearchResponse:
        filters = {
            field: value
            for field in ("isbn", "title", "author", "publisher")
            if (value := getattr(query, field))
        }
        if not filters:
            raise HTTPException(422, detail={
                "code": "BOOKMANAGER_NLK_SEARCH_REQUIRED",
                "message": "Provide ISBN, title, author, or publisher.",
            })

        key = settings.BOOKMANAGER_NLK_ISBN_API_KEY
        if key is None or not (api_key := key.get_secret_value().strip()):
            raise HTTPException(503, detail={
                "code": "BOOKMANAGER_NLK_NOT_CONFIGURED",
                "message": "The library ISBN API key is not configured on the backend.",
            })

        params = {**filters, "page_no": str(query.page), "page_size": str(query.page_size)}
        trace = (
            NlkEncodingTrace()
            if os.getenv("BOOKMANAGER_NLK_ENCODING_DEBUG", "").strip().lower() == "true"
            else None
        )
        try:
            payload = NlkIsbnClient().search(api_key, params, encoding_trace=trace)
            result = _map_response(payload, query, trace=trace)
        except NlkIsbnError as exc:
            status, code, message = _ERRORS[exc.args[0]]
            raise HTTPException(status, detail={"code": code, "message": message}) from None
        finally:
            if trace is not None:
                trace.emit()

        self._fill_missing_cover(result, query.isbn)
        return result

    @staticmethod
    def _fill_missing_cover(result: CatalogSearchResponse, isbn: str | None) -> None:
        if not isbn:
            return
        missing = [item for item in result.items if item.isbn == isbn and item.cover_url is None]
        if not missing:
            return
        key = settings.BOOKMANAGER_DATA4LIBRARY_API_KEY
        if key is None or not (api_key := key.get_secret_value().strip()):
            return
        # One lookup per ISBN search, even when NLK returns duplicate rows.
        cover_url = Data4LibraryClient().cover_url(api_key, isbn)
        if cover_url is not None:
            for item in missing:
                item.cover_url = cover_url
