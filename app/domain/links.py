"""Parsing and building of marketplace product links (PROJECT.md section 2.2).

Pure string logic: no network access. An Ozon short link `/t/<code>` is only
recognised here as `OzonShortLink`; expanding it needs a redirect request and
belongs to the service layer (PROJECT.md 2.15 R22).
"""

import re
from dataclasses import dataclass
from typing import Final
from typing import assert_never
from urllib.parse import parse_qsl
from urllib.parse import unquote_plus
from urllib.parse import urlsplit

from app.domain.exceptions import MultipleProductRefsError
from app.domain.exceptions import ProductRefParseError
from app.models.enums import Marketplace

MAX_INPUT_LENGTH = 2048
MAX_ARTICLE = 9_223_372_036_854_775_807  # BIGINT of products.article

_WB_HOSTS = frozenset({"wildberries.ru", "www.wildberries.ru", "wb.ru", "www.wb.ru"})
_OZON_HOSTS = frozenset({"ozon.ru", "www.ozon.ru"})
_TOKEN_EDGE_CHARS = "«»\"'()[]<>,.;:!?…"
MAX_SHORT_CODE_LENGTH = 32
_MALFORMED_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")

BARE_ARTICLE_MARKETPLACES: Final[tuple[Marketplace, ...]] = (
    Marketplace.wb,
    Marketplace.ozon,
)
"""Lookup order of a bare article: the one place that fixes it (R21)."""


@dataclass(frozen=True)
class ProductRef:
    """A marketplace and the article of a product on it."""

    marketplace: Marketplace
    article: int
    wb_size_id: int = 0


@dataclass(frozen=True)
class BareArticle:
    """An article typed without a marketplace; the marketplace is searched."""

    article: int


@dataclass(frozen=True)
class OzonShortLink:
    """An Ozon "Share" short link `ozon.ru/t/<code>`; the code is validated."""

    code: str


type ProductQuery = ProductRef | BareArticle | OzonShortLink


def ozon_short_link(code: str) -> OzonShortLink:
    """Validate a short-link code (ASCII letters and digits, 1..32); the one rule.

    The code goes into a request URL, hence the strict alphabet (R22).
    """
    if not (
        code.isascii() and code.isalnum() and 0 < len(code) <= MAX_SHORT_CODE_LENGTH
    ):
        raise ProductRefParseError("unsupported short link code")
    return OzonShortLink(code)


def _article(token: str) -> int:
    if not (token.isascii() and token.isdigit()):
        raise ProductRefParseError("article is not a plain number")
    value = int(token)
    if not 0 < value <= MAX_ARTICLE:
        raise ProductRefParseError("article is out of range")
    return value


def _wb_article(path: str) -> int:
    # Share sheets and browsers append a trailing slash to an otherwise valid
    # product URL. Extra path segments stay rejected.
    parts = path.rstrip("/").split("/")
    if len(parts) != 4 or parts[0] != "" or parts[1] != "catalog":
        raise ProductRefParseError("unsupported Wildberries path")
    if parts[3] != "detail.aspx":
        raise ProductRefParseError("unsupported Wildberries path")
    return _article(parts[2])


def _ozon_article(path: str) -> int:
    prefix = "/product/"
    if not path.startswith(prefix):
        raise ProductRefParseError("unsupported Ozon path")
    rest = path[len(prefix) :].removesuffix("/")
    if not rest or "/" in rest:
        raise ProductRefParseError("unsupported Ozon path")
    return _article(rest.rpartition("-")[2])


def _decode_query_component(component: str) -> str:
    # unquote_plus leaves malformed percent escapes unchanged, even in strict mode.
    if _MALFORMED_PERCENT_ESCAPE.search(component):
        raise ProductRefParseError("malformed location query")
    try:
        return unquote_plus(component, errors="strict")
    except UnicodeDecodeError:
        raise ProductRefParseError("malformed location query") from None


def _ozon_search_article(query: str) -> int:
    candidates: list[str] = []
    for field in query.split("&"):
        key, _, value = field.partition("=")
        if _decode_query_component(key) == "product_id":
            candidates.append(value)
    if len(candidates) != 1:
        raise ProductRefParseError("expected exactly one Ozon product_id")

    token = _decode_query_component(candidates[0])
    if len(token) > 19:
        raise ProductRefParseError("article is too long")
    return _article(token)


def _ozon_short_code(path: str) -> OzonShortLink:
    parts = path.removesuffix("/").split("/")
    if len(parts) != 3 or parts[0] != "" or parts[1] != "t":
        raise ProductRefParseError("unsupported Ozon path")
    return ozon_short_link(parts[2])


def _has_empty_port(netloc: str) -> bool:
    """Tell ``host:`` (a port is named but empty) from ``host``.

    ``urlsplit`` reports ``port is None`` for both, so the authority itself is
    the only place where the empty port is visible.
    """
    return netloc.endswith(":")


def parse_product_ref(text: str) -> ProductQuery:
    """Parse a product link into a `ProductRef`, bare digits into `BareArticle`.

    Bare digits carry no marketplace marker, so the marketplace stays open
    (`BARE_ARTICLE_MARKETPLACES`). The host is compared exactly after
    `urlsplit`, never by substring.
    """
    if len(text) > MAX_INPUT_LENGTH:
        raise ProductRefParseError("input is too long")
    value = text.strip()
    if not value:
        raise ProductRefParseError("input is empty")
    if value.isascii() and value.isdigit():
        return BareArticle(_article(value))
    return _parse_link(value)


def _parse_link(value: str) -> ProductRef | OzonShortLink:
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise ProductRefParseError("input contains whitespace")

    candidate = value if "://" in value else f"https://{value}"
    try:
        parts = urlsplit(candidate)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ProductRefParseError("malformed URL") from None
    if parts.scheme not in {"http", "https"}:
        raise ProductRefParseError("unsupported URL scheme")
    if (
        "@" in parts.netloc
        or port is not None
        or host is None
        or _has_empty_port(parts.netloc)
    ):
        raise ProductRefParseError("unsupported URL authority")

    if host in _WB_HOSTS:
        sizes = [
            value
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key == "size"
        ]
        if len(sizes) > 1:
            raise ProductRefParseError("duplicate Wildberries size")
        return ProductRef(
            Marketplace.wb, _wb_article(parts.path), _article(sizes[0]) if sizes else 0
        )
    if host in _OZON_HOSTS:
        if parts.path.startswith("/t/"):
            return _ozon_short_code(parts.path)
        return ProductRef(Marketplace.ozon, _ozon_article(parts.path))
    raise ProductRefParseError("unsupported host")


def parse_ozon_product_location(location: str) -> ProductRef:
    """Validate the `Location` of an expanded short link into an Ozon `ProductRef`.

    Accept a product path or an exact search path with one product ID, under
    the same strict HTTPS authority rules (R22 item 3).
    """
    if len(location) > MAX_INPUT_LENGTH:
        raise ProductRefParseError("location is too long")
    if any(ch.isspace() or not ch.isprintable() for ch in location):
        raise ProductRefParseError("location contains whitespace")
    try:
        parts = urlsplit(location)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ProductRefParseError("malformed location") from None
    if parts.scheme != "https" or not location.startswith("https://"):
        raise ProductRefParseError("unsupported location scheme")
    if (
        "@" in parts.netloc
        or port is not None
        or host not in _OZON_HOSTS
        or _has_empty_port(parts.netloc)
    ):
        raise ProductRefParseError("unsupported location host")
    if parts.path == "/search/":
        if "#" in location:
            raise ProductRefParseError("search location contains a fragment")
        return ProductRef(Marketplace.ozon, _ozon_search_article(parts.query))
    return ProductRef(Marketplace.ozon, _ozon_article(parts.path))


def extract_product_ref(text: str) -> ProductQuery:
    """Find the single product link inside free text, e.g. a "Share" message.

    The whole text goes through `parse_product_ref` first, so anything accepted
    before is accepted identically. Otherwise the text is split on whitespace,
    edge punctuation is stripped and every token except a bare number is judged
    by the strict parser. A bare number inside a sentence is a price or a size,
    not an article. No match re-raises the original error; several different
    products raise `MultipleProductRefsError`.
    """
    try:
        return parse_product_ref(text)
    except ProductRefParseError as whole_text_error:
        if len(text) > MAX_INPUT_LENGTH:
            raise
        refs: set[ProductRef | OzonShortLink] = set()
        for raw in text.split():
            token = raw.strip(_TOKEN_EDGE_CHARS)
            if token.isascii() and token.isdigit():
                continue
            try:
                refs.add(_parse_link(token))
            except ProductRefParseError:
                continue
        if not refs:
            raise whole_text_error from None
        if len(refs) > 1:
            raise MultipleProductRefsError(len(refs)) from None
        return next(iter(refs))


def build_product_url(
    marketplace: Marketplace, article: int, *, wb_size_id: int = 0
) -> str:
    """Build the canonical product URL; the only place that does it."""
    match marketplace:
        case Marketplace.wb:
            url = f"https://www.wildberries.ru/catalog/{article}/detail.aspx"
            return f"{url}?size={wb_size_id}" if wb_size_id else url
        case Marketplace.ozon:
            return f"https://www.ozon.ru/product/{article}/"
        case _:
            assert_never(marketplace)
