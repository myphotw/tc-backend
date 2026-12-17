"""Structure-only diagnostics for decoded NLK RESULT strings."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import re
from xml.parsers import expat


_HTML_FRAGMENT_TAGS = {"head", "body", "title", "div", "main", "section", "p", "h1", "pre"}
_TITLE_LIMIT = 256
_XML_CHILD_LIMIT = 32
_HTML_DOCTYPE = re.compile(r"^doctype\s+html(?:\s|$)", re.IGNORECASE | re.ASCII)
_HTTP_ERROR_TITLE = re.compile(r"^([45])[0-9]{2}\b", re.ASCII)
_ERROR_TITLES = {
    "access denied", "forbidden", "not found", "bad gateway", "gateway timeout",
    "service unavailable", "internal server error", "접근 거부", "서비스 오류",
}


def _first_character_kind(text: str) -> str:
    if not text:
        return "empty"
    first = text[0]
    punctuation = {
        "<": "markup_start", "{": "object_start", "[": "array_start",
        '"': "double_quote", "'": "single_quote", "-": "minus",
    }
    if first in punctuation:
        return punctuation[first]
    if first.isalpha():
        return "letter"
    if first.isdecimal():
        return "digit"
    return "other"


class _HtmlProbe(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.doctype = "absent"
        self._first_tag_is_html = False
        self._first_tag_is_fragment = False
        self._seen_tag = False
        self._title_present = False
        self._in_title = False
        self._title = ""

    def handle_decl(self, decl: str) -> None:
        if _HTML_DOCTYPE.match(decl):
            self.doctype = "html"
        elif decl[:7].lower() == "doctype" and self.doctype == "absent":
            self.doctype = "other"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._seen_tag:
            self._seen_tag = True
            self._first_tag_is_html = tag == "html"
            self._first_tag_is_fragment = tag in _HTML_FRAGMENT_TAGS
        if tag == "title" and not self._title_present:
            self._title_present = self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and len(self._title) < _TITLE_LIMIT:
            self._title += data[: _TITLE_LIMIT - len(self._title)]

    def document_kind(self) -> str | None:
        if self.doctype == "html" or self._first_tag_is_html:
            return "document"
        if self._first_tag_is_fragment:
            return "fragment"
        return None

    def title_shape(self) -> dict[str, object]:
        # Never return even a truncated title; only emit a fixed category.
        if not self._title_present:
            return {"present": False, "category": "absent"}
        title = " ".join(self._title.split()).casefold()
        match = _HTTP_ERROR_TITLE.match(title)
        if match:
            category = "http_4xx_hint" if match[1] == "4" else "http_5xx_hint"
        elif title in _ERROR_TITLES:
            category = "error_hint"
        else:
            category = "unclassified" if title else "empty"
        return {"present": True, "category": category}


class _XmlDoctypeBlocked(Exception):
    pass


def _safe_xml_name(name: str, known_names: set[str]) -> str | None:
    # Expat returns "namespace}local"; never reveal namespace URIs or arbitrary names.
    local = name.rsplit("}", 1)[-1]
    if len(local) <= 32 and local.isascii() and local.lower() in known_names:
        return local
    return None


def _xml_shape(text: str, known_names: set[str]) -> dict[str, object]:
    depth = child_count = 0
    root: str | None = None
    child_names: list[str] = []

    def start(name: str, _attrs: dict[str, str]) -> None:
        nonlocal depth, child_count, root
        if depth == 0:
            root = _safe_xml_name(name, known_names)
        elif depth == 1:
            child_count += 1
            if len(child_names) < _XML_CHILD_LIMIT:
                safe_name = _safe_xml_name(name, known_names)
                if safe_name is not None:
                    child_names.append(safe_name)
        depth += 1

    def end(_name: str) -> None:
        nonlocal depth
        depth -= 1

    def block_doctype(*_args: object) -> None:
        raise _XmlDoctypeBlocked()

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = block_doctype
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.ExternalEntityRefHandler = lambda *_args: 0
    try:
        parser.Parse(text, True)
    except _XmlDoctypeBlocked as exc:
        return {"parse_status": "skipped_doctype", "exception_type": type(exc).__name__}
    except (expat.ExpatError, ValueError, LookupError, RecursionError) as exc:
        return {"parse_status": "failed", "exception_type": type(exc).__name__}
    return {
        "parse_status": "succeeded",
        "root": root,
        "root_name_omitted": root is None,
        "direct_child_names": child_names,
        "direct_child_count": child_count,
        "omitted_child_count": child_count - len(child_names),
    }


def describe_result_string(value: str, *, parse_limit: int, xml_names: set[str]) -> dict[str, object]:
    # A leading BOM is not a useful format character. Preserve the original value
    # for the existing diagnostic json.loads check and trim only for classification.
    length = len(value)
    text = value.strip().lstrip("\ufeff").lstrip()
    first_kind = _first_character_kind(text)
    shape: dict[str, object] = {"string_length": length, "first_character_kind": first_kind}
    if length > parse_limit:
        shape.update(json_parse_status="skipped_size_limit", format="not_inspected")
        return shape
    try:
        json.loads(value)
    except (ValueError, RecursionError) as exc:
        shape.update(json_parse_status="failed", exception_type=type(exc).__name__)
    else:
        shape.update(json_parse_status="succeeded", format="json")
        return shape

    if first_kind == "markup_start":
        if not text.startswith("<?xml"):
            html = _HtmlProbe()
            html_failure = None
            try:
                html.feed(text)
                html.close()
            except (AssertionError, ValueError, RecursionError) as exc:
                html_failure = type(exc).__name__
            if (kind := html.document_kind()) is not None:
                details: dict[str, object] = {
                    "parse_status": "failed" if html_failure else "succeeded",
                    "document_kind": kind,
                    "doctype": html.doctype,
                    "title": html.title_shape(),
                }
                if html_failure:
                    details["exception_type"] = html_failure
                shape.update(format="html" if kind == "document" else "html_like", html=details)
                return shape
            if html_failure:
                shape["html_probe_exception_type"] = html_failure
        xml = _xml_shape(text, xml_names)
        shape.update(format="xml" if xml["parse_status"] == "succeeded" else "xml_like", xml=xml)
    elif first_kind in {"object_start", "array_start", "double_quote"}:
        shape["format"] = "json_like"
    else:
        shape["format"] = "empty" if not text else "plain_text"
    return shape
