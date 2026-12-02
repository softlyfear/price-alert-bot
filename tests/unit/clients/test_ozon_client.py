"""Unit tests for app.services.ozon_client.OzonClient (PAB-071, PAB-110).

The transport is replaced by `FakeOzonSession` and the access by
`StubOzonAccess` (`tests/unit/ozon_stubs.py`); no network, no browser. The
real `curl_cffi` transport is proved against a local server in
`tests/integration/test_ozon_transport_live.py`. The success body is the real
customer-supplied slice `tests/fixtures/ozon/entrypoint_3593896354.json` fed
byte-for-byte (`PROJECT.md` sections 2.11, 8.2). Every other body is derived
from it by `_body` (decode the widget states, edit one, re-encode) or is wholly
synthetic, and is marked as such; none claims more about the Ozon contract
than `PROJECT.md` section 2.11.

Expected categories come from the status map of `PROJECT.md` section 2.14 O4
(ticket PAB-110 AC7), not from the code: `3xx`/`403` renew the access once,
then `blocked`; `429` is `blocked` without a renewal; `404` is the only
`not_found`; other statuses are `transport_error`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple

import pytest
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
from curl_cffi.requests.exceptions import ProxyError
from loguru import logger

import app.services.ozon_client as ozon_module

if TYPE_CHECKING:
    from loguru import Message
    from loguru import Record

from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.schemas.marketplace import MarketplaceFetchResult
from app.schemas.marketplace import MarketplaceProductData
from app.services.ozon_access import OzonAccessStage
from app.services.ozon_access import OzonAccessUnavailable
from app.services.ozon_client import OzonClient
from app.services.ozon_client import OzonReply
from tests.unit.ozon_stubs import HANG
from tests.unit.ozon_stubs import FakeOzonSession
from tests.unit.ozon_stubs import Plan
from tests.unit.ozon_stubs import StubOzonAccess
from tests.unit.ozon_stubs import make_access

_ARTICLE = 3593896354
_NAME = "Лонгслив тельняшка длинный рукав 1 шт"
_PRICE_KOPECKS = 49500
_CARD_PRICE_KOPECKS = 47100
_FIXTURE_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "fixtures"
    / "ozon"
    / "entrypoint_3593896354.json"
)
_T = "\u2009"
_RUB = "\u20bd"
_URL = "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2"
_PRICE_KEY = "webPrice-3121879-default-1"
_HEADING_KEY = "webProductHeading-3385933-default-1"
_SKU_KEY = "webDetailSKU-3385551-default-1"
_TRAP_KEY = "webPriceDecreasedCompact-3156513-default-1"


class _Raw(NamedTuple):
    """A widget-state value written to the body as-is (not re-encoded)."""

    text: str


def _capture_records() -> tuple[list[Record], int]:
    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    return records, logger.add(_sink, level=0)


class _Run(NamedTuple):
    result: MarketplaceFetchResult
    records: list[Record]
    session: FakeOzonSession
    access: StubOzonAccess


async def _run(
    *plans: Plan,
    access: StubOzonAccess | None = None,
    article: int = _ARTICLE,
) -> _Run:
    """One `get_product_data` on a planned transport, with the log captured."""
    session = FakeOzonSession(*plans)
    provider = access or StubOzonAccess()
    records, sink_id = _capture_records()
    try:
        result = await OzonClient(session, provider).get_product_data(article)
    finally:
        logger.remove(sink_id)
    return _Run(result, records, session, provider)


async def _fetch(
    *plans: Plan, article: int = _ARTICLE
) -> tuple[MarketplaceFetchResult, list[Record]]:
    run = await _run(*plans, article=article)
    return run.result, run.records


def _ok(body: bytes) -> OzonReply:
    return OzonReply(200, body)


def _status_only(status: int) -> OzonReply:
    """A non-2xx reply: the transport never reads its body (`body is None`)."""
    return OzonReply(status, None)


@pytest.fixture(scope="module")
def fixture_bytes() -> bytes:
    return _FIXTURE_PATH.read_bytes()


def _body(
    edit: Callable[[dict[str, Any]], None] | None = None,
    *,
    drop: tuple[str, ...] = (),
) -> bytes:
    """The fixture with its widget states decoded, edited and re-encoded.

    `edit` receives `{key: decoded_state}`; assigning a `_Raw` writes that
    text verbatim, any other value is JSON-encoded. Unedited states keep
    their content, so a derived body differs from the real one only where
    the test says so.
    """
    envelope = json.loads(_FIXTURE_PATH.read_bytes())
    decoded: dict[str, Any] = {
        k: json.loads(v) for k, v in envelope["widgetStates"].items()
    }
    for key in drop:
        del decoded[key]
    if edit is not None:
        edit(decoded)
    envelope["widgetStates"] = {
        k: v.text if isinstance(v, _Raw) else json.dumps(v, ensure_ascii=False)
        for k, v in decoded.items()
    }
    return json.dumps(envelope, ensure_ascii=False).encode()


def _with_price(text: Any) -> bytes:
    def edit(d: dict[str, Any]) -> None:
        d[_PRICE_KEY]["price"] = text

    return _body(edit)


def _with_card_price(text: Any) -> bytes:
    def edit(d: dict[str, Any]) -> None:
        d[_PRICE_KEY]["cardPrice"] = text

    return _body(edit)


def _with_title(text: Any) -> bytes:
    def edit(d: dict[str, Any]) -> None:
        d[_HEADING_KEY]["title"] = text

    return _body(edit)


def _failure(reason: FetchFailureReason, detail: str) -> MarketplaceFetchFailure:
    return MarketplaceFetchFailure(reason=reason, detail=detail)


# --- success and the request ------------------------------------------------


@pytest.mark.asyncio
async def test_success_on_fixture_returns_name_and_the_card_price(
    fixture_bytes: bytes,
) -> None:
    """Page prices: 495 (no Ozon card), 471 (card), 1 742 (crossed out). Only
    471 is tracked; `price` instead of `cardPrice` would give 49500."""
    run = await _run(_ok(fixture_bytes))

    assert run.result == MarketplaceProductData(
        name=_NAME, price=_CARD_PRICE_KOPECKS, is_ozon_card_price=True
    )
    assert run.records == []
    assert len(run.session.requests) == 1
    assert run.access.invalidated == []


@pytest.mark.asyncio
async def test_request_carries_url_parameter_access_and_bounds(
    fixture_bytes: bytes,
) -> None:
    run = await _run(_ok(fixture_bytes))

    url, params, access, timeout, max_body = run.session.requests[0]
    assert url == _URL
    assert params == {"url": f"/product/{_ARTICLE}/"}
    assert access == make_access(1)
    assert timeout == 10.0
    assert max_body == 4_194_304


# --- status map (PAB-110 AC7) -------------------------------------------------


class _Cell(NamedTuple):
    id: str
    plans: tuple[Plan, ...]
    reason: FetchFailureReason
    detail: str
    requests: int
    invalidations: int


_CELLS = [
    _Cell("429", (_status_only(429),), FetchFailureReason.blocked, "HTTP 429", 1, 0),
    _Cell("404", (_status_only(404),), FetchFailureReason.not_found, "HTTP 404", 1, 0),
    _Cell(
        "500",
        (_status_only(500),),
        FetchFailureReason.transport_error,
        "HTTP 500",
        1,
        0,
    ),
    _Cell(
        "307-307",
        (_status_only(307), _status_only(307)),
        FetchFailureReason.blocked,
        "HTTP 307",
        2,
        1,
    ),
    _Cell(
        "403-403",
        (_status_only(403), _status_only(403)),
        FetchFailureReason.blocked,
        "HTTP 403",
        2,
        1,
    ),
    _Cell(
        "403-then-429",
        (_status_only(403), _status_only(429)),
        FetchFailureReason.blocked,
        "HTTP 429",
        2,
        1,
    ),
    _Cell(
        "403-then-404",
        (_status_only(403), _status_only(404)),
        FetchFailureReason.not_found,
        "HTTP 404",
        2,
        1,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("cell", _CELLS, ids=[c.id for c in _CELLS])
async def test_status_cell_gives_the_outcome_request_count_and_invalidations(
    cell: _Cell,
) -> None:
    run = await _run(*cell.plans)

    assert run.result == MarketplaceFetchFailure(reason=cell.reason, detail=cell.detail)
    assert len(run.session.requests) == cell.requests
    assert len(run.access.invalidated) == cell.invalidations
    assert run.access.get_calls == cell.requests


@pytest.mark.asyncio
async def test_persistent_refusal_costs_one_access_acquisition_per_article() -> None:
    """Two articles under a standing `307`: the second refusal of each article
    does not invalidate the renewed access: 2 renewals (not 4) for both."""
    access = StubOzonAccess()
    session = FakeOzonSession(_status_only(307))
    client = OzonClient(session, access)

    first = await client.get_product_data(_ARTICLE)
    second = await client.get_product_data(_ARTICLE + 1)

    blocked = MarketplaceFetchFailure(
        reason=FetchFailureReason.blocked, detail="HTTP 307"
    )
    assert (first, second) == (blocked, blocked)
    assert len(session.requests) == 4
    assert len(access.invalidated) == 2
    assert len(access.issued) == 3  # the first access and one renewal per article


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [307, 301, 302, 308, 403], ids=str)
async def test_refusal_then_200_returns_data_with_the_new_access(
    first: int, fixture_bytes: bytes
) -> None:
    """The second request carries the cookies of the NEW access (the stub
    issues access 2 after `invalidate`), the first one those of access 1."""
    run = await _run(_status_only(first), _ok(fixture_bytes))

    assert run.result == MarketplaceProductData(
        name=_NAME, price=_CARD_PRICE_KOPECKS, is_ozon_card_price=True
    )
    assert [r[2] for r in run.session.requests] == [make_access(1), make_access(2)]
    assert run.access.invalidated == [make_access(1)]
    assert run.access.get_calls == 2
    assert [r["level"].name for r in run.records] == ["INFO"]


@pytest.mark.asyncio
async def test_third_request_is_never_made_after_two_refusals() -> None:
    run = await _run(_status_only(403), _status_only(403), _ok(b"{}"))

    assert len(run.session.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    [s for s in OzonAccessStage if s is not OzonAccessStage.proxy_failed],
    ids=lambda s: s.value,
)
async def test_access_refusal_is_blocked_without_any_request(
    stage: OzonAccessStage,
) -> None:
    access = StubOzonAccess(OzonAccessUnavailable(stage, "SECRET-DETAIL-MARKER"))

    run = await _run(_ok(b"{}"), access=access)

    assert run.result == MarketplaceFetchFailure(
        reason=FetchFailureReason.blocked,
        detail=f"Ozon access unavailable: {stage}",
    )
    assert run.session.requests == []
    assert run.access.invalidated == []
    assert [r["level"].name for r in run.records] == ["WARNING"]
    assert "SECRET-DETAIL-MARKER" not in run.records[0]["message"]


@pytest.mark.asyncio
async def test_proxy_failed_refusal_is_transport_error_without_any_request() -> None:
    """The proxy refused, not Ozon: not `blocked` (PAB-111 AC4)."""
    access = StubOzonAccess(
        OzonAccessUnavailable(OzonAccessStage.proxy_failed, "proxy_auth_failed")
    )

    run = await _run(_ok(b"{}"), access=access)

    assert run.result == MarketplaceFetchFailure(
        reason=FetchFailureReason.transport_error,
        detail="Ozon access unavailable: proxy_failed",
    )
    assert run.session.requests == []
    assert run.access.invalidated == []
    assert [r["level"].name for r in run.records] == ["WARNING"]
    # The detail of this stage is a closed constant (no host, no credentials):
    # the operator sees which check failed.
    assert "proxy_auth_failed" in run.records[0]["message"]


@pytest.mark.asyncio
async def test_refusal_then_access_refusal_is_blocked_after_one_request() -> None:
    access = StubOzonAccess(
        None, OzonAccessUnavailable(OzonAccessStage.paused, "pause")
    )

    run = await _run(_status_only(307), access=access)

    assert run.result == MarketplaceFetchFailure(
        reason=FetchFailureReason.blocked,
        detail="Ozon access unavailable: paused",
    )
    assert len(run.session.requests) == 1
    assert len(run.access.invalidated) == 1


@pytest.mark.asyncio
async def test_refusal_logs_info_for_renewal_then_warning_for_second_refusal() -> None:
    run = await _run(_status_only(403), _status_only(403))

    assert [r["level"].name for r in run.records] == ["INFO", "WARNING"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429])
async def test_blocked_body_never_reaches_detail_or_log(status: int) -> None:
    """A refusal reply carries no body at all (`None`), so a challenge text
    cannot leak; `detail` is the status literal."""
    result, records = await _fetch(_status_only(status), _status_only(status))

    assert isinstance(result, MarketplaceFetchFailure)
    assert result.detail == f"HTTP {status}"
    assert all("incident" not in r["message"].lower() for r in records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "detail"),
    [
        (CurlConnectionError("refused SECRET-EXC-MARKER"), "ConnectionError"),
        (ProxyError("proxy SECRET-EXC-MARKER"), "ProxyError"),
    ],
    ids=["connection-error", "proxy-error"],
)
async def test_curl_errors_are_transport_error_named_by_class(
    exc: Exception, detail: str
) -> None:
    run = await _run(exc)

    assert run.result == MarketplaceFetchFailure(
        reason=FetchFailureReason.transport_error, detail=detail
    )
    assert [r["level"].name for r in run.records] == ["WARNING"]
    assert "SECRET-EXC-MARKER" not in run.records[0]["message"]
    assert run.access.invalidated == []
    assert len(run.session.requests) == 1
    assert run.access.get_calls == 1


@pytest.mark.asyncio
async def test_stalled_attempt_hits_the_deadline_as_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(OzonClient, "TIMEOUT_SECONDS", 0.05)

    run = await asyncio.wait_for(_run(HANG), timeout=5)

    assert run.result == MarketplaceFetchFailure(
        reason=FetchFailureReason.transport_error, detail="TimeoutError"
    )
    assert [r["level"].name for r in run.records] == ["WARNING"]
    assert run.access.invalidated == []


@pytest.mark.asyncio
async def test_cancellation_propagates_and_is_not_swallowed() -> None:
    session = FakeOzonSession(HANG)
    client = OzonClient(session, StubOzonAccess())
    task = asyncio.create_task(client.get_product_data(_ARTICLE))
    await asyncio.wait_for(session.started.wait(), timeout=5)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)


# --- bad_payload -----------------------------------------------------------


def _duplicate_price(d: dict[str, Any]) -> None:
    d["webPrice-999-default-1"] = d[_PRICE_KEY]


def _foreign_sku(d: dict[str, Any]) -> None:
    d[_SKU_KEY]["copyText"] = "1234567"


def _sku_not_string(d: dict[str, Any]) -> None:
    d[_SKU_KEY]["copyText"] = _ARTICLE


def _sku_without_copy_text(d: dict[str, Any]) -> None:
    del d[_SKU_KEY]["copyText"]


def _unavailable(d: dict[str, Any]) -> None:
    d[_PRICE_KEY]["isAvailable"] = False


def _available_as_string(d: dict[str, Any]) -> None:
    d[_PRICE_KEY]["isAvailable"] = "true"


def _price_state_not_json(d: dict[str, Any]) -> None:
    d[_PRICE_KEY] = _Raw("{not json")


def _price_state_not_a_string(d: dict[str, Any]) -> None:
    d[_PRICE_KEY] = _Raw("null")


def _no_heading_title(d: dict[str, Any]) -> None:
    del d[_HEADING_KEY]["title"]


_VALIDATION = "ValidationError"

_BAD_PAYLOAD_CELLS: list[tuple[str, bytes, str]] = [
    ("not-json", b"<html>captcha</html>", _VALIDATION),
    ("empty-body", b"", _VALIDATION),
    ("top-level-array", b"[]", _VALIDATION),
    ("no-widget-states", b'{"layout": []}', _VALIDATION),
    ("widget-state-not-a-string", b'{"widgetStates": {"webPrice-1": 5}}', _VALIDATION),
    ("price-state-not-json", _body(_price_state_not_json), _VALIDATION),
    ("price-state-json-null", _body(_price_state_not_a_string), _VALIDATION),
    ("two-price-widgets", _body(_duplicate_price), "webPrice ambiguous"),
    (
        "price-missing-only-decreased-compact-remains",
        _body(drop=(_PRICE_KEY,)),
        "webPrice missing",
    ),
    (
        "heading-widget-missing",
        _body(drop=(_HEADING_KEY,)),
        "webProductHeading missing",
    ),
    ("sku-widget-missing", _body(drop=(_SKU_KEY,)), "webDetailSKU missing"),
    ("sku-of-another-article", _body(_foreign_sku), "article mismatch"),
    ("sku-copy-text-not-string", _body(_sku_not_string), _VALIDATION),
    ("sku-without-copy-text", _body(_sku_without_copy_text), _VALIDATION),
    ("is-available-false", _body(_unavailable), "isAvailable is false"),
    ("is-available-string", _body(_available_as_string), _VALIDATION),
    ("title-missing", _body(_no_heading_title), _VALIDATION),
    ("price-without-group-separator", _with_price(f"1742{_T}{_RUB}"), _VALIDATION),
    ("price-nbsp", _with_price(f"495\u00a0{_RUB}"), _VALIDATION),
    ("price-unparseable", _with_price("по запросу"), _VALIDATION),
    ("price-zero", _with_price(f"0{_T}{_RUB}"), _VALIDATION),
    ("price-number", _with_price(495), _VALIDATION),
    (
        "card-price-over-int32",
        _with_card_price(f"21{_T}474{_T}837{_T}{_RUB}"),
        _VALIDATION,
    ),
    ("title-151-chars", _with_title("т" * 151), _VALIDATION),
    ("title-1-char", _with_title("т"), _VALIDATION),
    ("title-empty", _with_title(""), _VALIDATION),
    ("title-not-string", _with_title(37), _VALIDATION),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "detail"),
    [(b, d) for _id, b, d in _BAD_PAYLOAD_CELLS],
    ids=[i for i, _b, _d in _BAD_PAYLOAD_CELLS],
)
async def test_bad_payload_cell_is_marked_with_one_error_log(
    body: bytes, detail: str
) -> None:
    """Synthetic derivatives of the fixture (or wholly synthetic bodies)."""
    result, records = await _fetch(_ok(body))

    assert result == _failure(FetchFailureReason.bad_payload, detail)
    assert [r["level"].name for r in records] == ["ERROR"]


def test_prefix_trap_cell_really_keeps_the_decreased_compact_widget() -> None:
    """Guard of the cell above: without `webPrice-*` the body still has the
    real `webPriceDecreasedCompact-*` key, whose segment is a different
    component."""
    widget_states = json.loads(_body(drop=(_PRICE_KEY,)))["widgetStates"]

    assert _TRAP_KEY in widget_states
    assert not any(k.startswith("webPrice-") for k in widget_states)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "ok"),
    [("тт", True), ("т" * 150, True), ("т", False), ("т" * 151, False)],
    ids=["2", "150", "1", "151"],
)
async def test_title_length_boundary_2_to_150(title: str, ok: bool) -> None:
    result, _ = await _fetch(_ok(_with_title(title)))

    if ok:
        assert result == MarketplaceProductData(
            name=title, price=_CARD_PRICE_KOPECKS, is_ozon_card_price=True
        )
    else:
        assert isinstance(result, MarketplaceFetchFailure)
        assert result.reason is FetchFailureReason.bad_payload


@pytest.mark.asyncio
async def test_price_at_int32_limit_is_accepted() -> None:
    """21 474 836 rubles = 2 147 483 600 kopecks, the largest ruble amount
    under 2 147 483 647 kopecks."""

    def edit(d: dict[str, Any]) -> None:
        d[_PRICE_KEY]["price"] = f"21{_T}474{_T}836{_T}{_RUB}"
        del d[_PRICE_KEY]["cardPrice"]

    result, _ = await _fetch(_ok(_body(edit)))

    assert result == MarketplaceProductData(name=_NAME, price=2_147_483_600)


@pytest.mark.asyncio
@pytest.mark.parametrize("card_price", [None, "по запросу"], ids=["absent", "bad"])
async def test_without_a_usable_card_price_the_regular_price_is_tracked(
    card_price: str | None,
) -> None:
    def edit(d: dict[str, Any]) -> None:
        if card_price is None:
            del d[_PRICE_KEY]["cardPrice"]
        else:
            d[_PRICE_KEY]["cardPrice"] = card_price

    result, _ = await _fetch(_ok(_body(edit)))

    assert result == MarketplaceProductData(
        name=_NAME, price=_PRICE_KOPECKS, is_ozon_card_price=False
    )


@pytest.mark.asyncio
async def test_equal_card_and_regular_prices_keep_the_card_source() -> None:
    result, _ = await _fetch(_ok(_with_card_price("495\u2009₽")))

    assert result == MarketplaceProductData(
        name=_NAME, price=49_500, is_ozon_card_price=True
    )


@pytest.mark.asyncio
async def test_unknown_extra_widgets_and_keys_do_not_break_parsing() -> None:
    """Synthetic: an extra widget and an extra key inside a read state."""

    def edit(d: dict[str, Any]) -> None:
        d["webSomethingNew-1-default-1"] = {"anything": [1, 2, 3]}
        d[_PRICE_KEY]["synthetic_extra"] = {"x": 1}

    result, _ = await _fetch(_ok(_body(edit)))

    assert result == MarketplaceProductData(
        name=_NAME, price=_CARD_PRICE_KOPECKS, is_ozon_card_price=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        _with_price("SECRET-MARKER-495"),
        _with_title("SECRET-MARKER" + "т" * 200),
        b"SECRET-MARKER{",
    ],
    ids=["price", "title", "not-json"],
)
async def test_bad_payload_never_leaks_input_into_detail_or_log(body: bytes) -> None:
    """`str(e)` of a pydantic error echoes the input value; only the class
    name may reach `detail` and the log."""
    result, records = await _fetch(_ok(body))

    assert isinstance(result, MarketplaceFetchFailure)
    assert result.detail == _VALIDATION
    assert len(records) == 1
    assert "SECRET-MARKER" not in records[0]["message"]
    assert "SECRET-MARKER" not in str(records[0]["extra"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("drop", "detail"),
    [
        ((_PRICE_KEY,), "webPrice missing"),
        ((_HEADING_KEY,), "webProductHeading missing"),
        ((_SKU_KEY,), "webDetailSKU missing"),
    ],
    ids=["price", "heading", "sku"],
)
async def test_missing_widget_is_named_in_detail_and_log_without_ids(
    drop: tuple[str, ...], detail: str
) -> None:
    result, records = await _fetch(_ok(_body(drop=drop)))

    assert result == _failure(FetchFailureReason.bad_payload, detail)
    assert [r["level"].name for r in records] == ["ERROR"]
    assert detail in records[0]["message"]
    assert "3121879" not in records[0]["message"]


# --- stock subscription (PAB-147) ------------------------------------------


_STOCK_ARTICLE = 1  # True must not match, even though True == 1 in Python.
_STOCK_NAME = "Учебный термос"
_STOCK_HEADING = "webProductHeading-synthetic-heading"
_STOCK_SKU = "webDetailSKU-synthetic-sku"
_STOCK_CART = "webAddToCart-synthetic-cart"
_STOCK_PRICE = "webPrice-synthetic-price"
_STOCK_FIXTURE = _FIXTURE_PATH.with_name("entrypoint_subscribe_synthetic.json")
_BUTTON = ("firstButton",)
_ACTION = (*_BUTTON, "toCart", "action")
_ABSENT = object()


@pytest.fixture
def stock_states() -> dict[str, str]:
    states: dict[str, str] = json.loads(_STOCK_FIXTURE.read_bytes())["widgetStates"]
    return states


def _edit_subscription(raw: str, path: tuple[str, ...], value: object = _ABSENT) -> str:
    state = json.loads(raw)
    target = state
    for key in path[:-1]:
        target = target[key]
    if value is _ABSENT:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return json.dumps(state)


def _stock_body(states: dict[str, str]) -> bytes:
    return json.dumps({"widgetStates": states}).encode()


def _raw_json_object(*pairs: tuple[str, bytes]) -> bytes:
    return (
        b"{"
        + b",".join(json.dumps(key).encode() + b":" + value for key, value in pairs)
        + b"}"
    )


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


def _stock_body_with_repeated_cart(
    states: dict[str, str], first: str, second: str
) -> bytes:
    widget_pairs = [
        (key, json.dumps(value).encode())
        for key, value in [*states.items(), (_STOCK_CART, first), (_STOCK_CART, second)]
    ]
    return _raw_json_object(("widgetStates", _raw_json_object(*widget_pairs)))


async def _run_stock(body: bytes) -> _Run:
    run = await _run(_ok(body), article=_STOCK_ARTICLE)
    assert run.session.requests == [
        (_URL, {"url": "/product/1/"}, make_access(1), 10.0, 4_194_304)
    ]
    assert run.access.get_calls == 1
    assert run.access.invalidated == []
    assert not run.session.closed
    return run


def _assert_out_of_stock(result: MarketplaceFetchResult, name: str) -> None:
    assert isinstance(result, MarketplaceFetchFailure)
    assert result.reason is FetchFailureReason.out_of_stock
    assert result.product_name == name


def _assert_stock_bad_payload(result: MarketplaceFetchResult) -> None:
    assert isinstance(result, MarketplaceFetchFailure)
    assert result.reason is FetchFailureReason.bad_payload
    assert result.product_name is None


# --- shared response ambiguity (PAB-150) ---------------------------------


_AVAILABLE_PRICE = '{"isAvailable":true,"price":"659\u2009₽","cardPrice":"599\u2009₽"}'
_UNAVAILABLE_PRICE = (
    '{"isAvailable":false,"price":"659\u2009₽","cardPrice":"599\u2009₽"}'
)


class _ResponseCase(NamedTuple):
    states: dict[str, str]
    outcome: MarketplaceFetchResult


@pytest.fixture(params=["priced", "stock-without-price", "stock-with-false"])
def response_case(
    request: pytest.FixtureRequest, stock_states: dict[str, str]
) -> _ResponseCase:
    if request.param == "priced":
        stock_states[_STOCK_PRICE] = _AVAILABLE_PRICE
        return _ResponseCase(
            stock_states,
            MarketplaceProductData(
                name=_STOCK_NAME, price=59_900, is_ozon_card_price=True
            ),
        )
    if request.param == "stock-with-false":
        stock_states[_STOCK_PRICE] = _UNAVAILABLE_PRICE
    return _ResponseCase(
        stock_states,
        MarketplaceFetchFailure(
            reason=FetchFailureReason.out_of_stock,
            detail="stock subscription confirmed",
            product_name=_STOCK_NAME,
        ),
    )


def _ordered_repeat(valid: bytes, other: bytes, order: str) -> tuple[bytes, bytes]:
    return {
        "valid-first": (valid, other),
        "valid-last": (other, valid),
        "identical": (valid, valid),
    }[order]


def _repeated_member(
    members: dict[str, object], key: str, values: tuple[bytes, bytes]
) -> bytes:
    return _raw_json_object(
        *((name, _json_bytes(value)) for name, value in members.items() if name != key),
        *((key, value) for value in values),
    )


@pytest.mark.asyncio
async def test_unique_response_yields_expected_outcome(
    response_case: _ResponseCase,
) -> None:
    run = await _run_stock(_stock_body(response_case.states))

    assert run.result == response_case.outcome


@pytest.mark.asyncio
async def test_unique_but_foreign_sku_is_rejected(
    response_case: _ResponseCase,
) -> None:
    run = await _run_stock(
        _stock_body(response_case.states | {_STOCK_SKU: '{"copyText":"2"}'})
    )

    assert run.result == _failure(FetchFailureReason.bad_payload, "article mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["valid-first", "valid-last", "identical"])
async def test_repeated_root_widget_states_cannot_establish_outcome(
    response_case: _ResponseCase, order: str
) -> None:
    other_states = response_case.states | {_STOCK_SKU: '{"copyText":"2"}'}
    values = _ordered_repeat(
        _json_bytes(response_case.states), _json_bytes(other_states), order
    )
    run = await _run_stock(_repeated_member({}, "widgetStates", values))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["valid-first", "valid-last", "identical"])
@pytest.mark.parametrize(
    ("key", "alternate"),
    [
        pytest.param(_STOCK_SKU, '{"copyText":"2"}', id="sku"),
        pytest.param(_STOCK_HEADING, '{"title":"Другой заголовок"}', id="heading"),
    ],
)
async def test_repeated_full_identity_widget_key_cannot_establish_outcome(
    response_case: _ResponseCase,
    key: str,
    alternate: str,
    order: str,
) -> None:
    values = _ordered_repeat(
        _json_bytes(response_case.states[key]), _json_bytes(alternate), order
    )
    widgets = _repeated_member(dict(response_case.states), key, values)
    run = await _run_stock(_raw_json_object(("widgetStates", widgets)))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["valid-first", "valid-last", "identical"])
@pytest.mark.parametrize(
    ("key", "field", "alternate"),
    [
        pytest.param(_STOCK_SKU, "copyText", "2", id="copyText"),
        pytest.param(_STOCK_HEADING, "title", "Другой заголовок", id="title"),
    ],
)
async def test_repeated_read_identity_field_cannot_establish_outcome(
    response_case: _ResponseCase,
    key: str,
    field: str,
    alternate: str,
    order: str,
) -> None:
    state: dict[str, object] = json.loads(response_case.states[key])
    values = _ordered_repeat(_json_bytes(state[field]), _json_bytes(alternate), order)
    run = await _run_stock(
        _stock_body(
            response_case.states
            | {key: _repeated_member(state, field, values).decode()}
        )
    )

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["valid-first", "valid-last", "identical"])
@pytest.mark.parametrize(
    "price", [_AVAILABLE_PRICE, _UNAVAILABLE_PRICE], ids=["priced", "stock"]
)
async def test_repeated_full_price_widget_key_cannot_establish_outcome(
    stock_states: dict[str, str], price: str, order: str
) -> None:
    alternate = price.replace("599", "399")
    values = _ordered_repeat(_json_bytes(price), _json_bytes(alternate), order)
    widgets = _repeated_member(dict(stock_states), _STOCK_PRICE, values)

    run = await _run_stock(_raw_json_object(("widgetStates", widgets)))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["valid-first", "valid-last", "identical"])
@pytest.mark.parametrize(
    "price", [_AVAILABLE_PRICE, _UNAVAILABLE_PRICE], ids=["priced", "stock"]
)
@pytest.mark.parametrize(
    ("field", "available_alternate", "unavailable_alternate"),
    [
        ("isAvailable", False, True),
        ("price", "359\u2009₽", "359\u2009₽"),
        ("cardPrice", "399\u2009₽", "399\u2009₽"),
    ],
)
async def test_repeated_read_price_field_cannot_establish_outcome(
    stock_states: dict[str, str],
    price: str,
    field: str,
    available_alternate: object,
    unavailable_alternate: object,
    order: str,
) -> None:
    state: dict[str, object] = json.loads(price)
    alternate = available_alternate if state["isAvailable"] else unavailable_alternate
    values = _ordered_repeat(_json_bytes(state[field]), _json_bytes(alternate), order)
    stock_states[_STOCK_PRICE] = _repeated_member(state, field, values).decode()

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        _STOCK_SKU,
        _STOCK_HEADING,
        _STOCK_PRICE,
    ],
)
async def test_two_distinct_full_names_of_a_price_component_are_ambiguous(
    stock_states: dict[str, str], key: str
) -> None:
    stock_states[_STOCK_PRICE] = _AVAILABLE_PRICE
    stock_states[f"{key}-extra"] = stock_states[key]

    run = await _run_stock(_stock_body(stock_states))

    component = key.split("-", 1)[0]
    assert run.result == _failure(
        FetchFailureReason.bad_payload, f"{component} ambiguous"
    )


@pytest.mark.asyncio
async def test_unrelated_repeats_and_nested_read_field_names_do_not_change_outcome(
    response_case: _ResponseCase,
) -> None:
    states = response_case.states
    nested = (
        ',"unused":1,"unused":2,"ignored":'
        '{"copyText":"2","copyText":"3","title":"xx","title":"yy",'
        '"isAvailable":false,"isAvailable":true,"price":"bad","price":"worse",'
        '"cardPrice":"bad","cardPrice":"worse","widgetStates":{},"widgetStates":[]}}'
    )
    unread_here = {
        _STOCK_SKU: ',"title":"xx","title":"yy"',
        _STOCK_HEADING: ',"copyText":"2","copyText":"3"',
        _STOCK_PRICE: ',"title":"xx","title":"yy"',
    }
    selected_pairs = [
        (
            key,
            _json_bytes(
                raw if key == _STOCK_CART else raw[:-1] + unread_here[key] + nested
            ),
        )
        for key, raw in states.items()
    ]
    prefix_trap_pairs = [
        (key, _json_bytes(raw))
        for key in (
            "webDetailSKUExtra-other",
            "webProductHeadingExtra-other",
            _TRAP_KEY,
        )
        for raw in ("{}", "{")
    ]
    body = _raw_json_object(
        ("widgetStates", _raw_json_object(*selected_pairs, *prefix_trap_pairs)),
        ("ignored", b'{"widgetStates":{},"widgetStates":[]}'),
        ("ignored", b"[]"),
    )

    run = await _run_stock(body)

    assert run.result == response_case.outcome


def _assert_safe_parse_failure(run: _Run, detail: str, *sensitive: str) -> None:
    assert run.result == _failure(FetchFailureReason.bad_payload, detail)
    assert [r["level"].name for r in run.records] == ["ERROR"]
    record = run.records[0]
    assert record["message"] == f"Ozon article 1: {detail} (bad_payload)"
    assert record["exception"] is None
    channels = (str(run.result.model_dump()), repr(run.records))
    for value in sensitive:
        assert all(value not in channel for channel in channels)


@pytest.mark.asyncio
async def test_duplicate_read_field_does_not_log_or_return_source_values(
    response_case: _ResponseCase,
) -> None:
    values = ("SYNTHETIC-FIRST-TITLE", "SYNTHETIC-SECOND-TITLE")
    heading = _repeated_member(
        {}, "title", (_json_bytes(values[0]), _json_bytes(values[1]))
    )
    body = _stock_body(response_case.states | {_STOCK_HEADING: heading.decode()})
    assert all(value.encode() in body for value in values)

    run = await _run_stock(body)

    _assert_safe_parse_failure(
        run, "_UnverifiableProductJSON", *values, heading.decode(), body.decode()
    )


@pytest.mark.asyncio
async def test_one_subscription_state_confirms_absence_without_price() -> None:
    run = await _run_stock(_STOCK_FIXTURE.read_bytes())

    _assert_out_of_stock(run.result, _STOCK_NAME)


@pytest.mark.asyncio
@pytest.mark.parametrize("renamed_and_reordered", [False, True])
async def test_agreeing_cart_states_confirm_absence_independent_of_suffix_and_order(
    stock_states: dict[str, str], renamed_and_reordered: bool
) -> None:
    first = stock_states.pop(_STOCK_CART)
    other = _edit_subscription(first, (*_BUTTON, "sku"), "1")
    other = _edit_subscription(other, (*_ACTION, "params", "sku"), 1)
    if renamed_and_reordered:
        stock_states.update({"webAddToCart-beta": other, "webAddToCart-alpha": first})
    else:
        stock_states.update({_STOCK_CART: first, "webAddToCart-other": other})
    stock_states["webAddToCartCompact-synthetic-prefix-trap"] = "{"
    stock_states["webPriceDecreasedCompact-synthetic-prefix-trap"] = "{"

    run = await _run_stock(_stock_body(stock_states))

    _assert_out_of_stock(run.result, _STOCK_NAME)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "valid"),
    [
        pytest.param("Ч", False, id="one-character"),
        pytest.param("Ча", True, id="minimum-length"),
        pytest.param("Т" * 150, True, id="maximum-length"),
        pytest.param("Т" * 151, False, id="too-long"),
    ],
)
async def test_subscription_requires_a_valid_product_name_length(
    stock_states: dict[str, str], title: str, valid: bool
) -> None:
    stock_states[_STOCK_HEADING] = json.dumps({"title": title})
    run = await _run_stock(_stock_body(stock_states))

    if valid:
        _assert_out_of_stock(run.result, title)
    else:
        _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_subscription", [True, False])
async def test_false_availability_needs_a_confirmed_subscription(
    stock_states: dict[str, str], has_subscription: bool
) -> None:
    stock_states[_STOCK_PRICE] = json.dumps(
        {"isAvailable": False, "price": "659\u2009₽"}
    )
    if not has_subscription:
        del stock_states[_STOCK_CART]
    run = await _run_stock(_stock_body(stock_states))

    if has_subscription:
        _assert_out_of_stock(run.result, _STOCK_NAME)
    else:
        assert run.result == _failure(
            FetchFailureReason.bad_payload, "isAvailable is false"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card_price", "expected", "is_card"),
    [
        pytest.param("599\u2009₽", 59_900, True, id="card"),
        pytest.param(None, 65_900, False, id="regular-if-card-absent"),
        pytest.param("по запросу", 65_900, False, id="regular-if-card-unusable"),
    ],
)
async def test_available_price_takes_priority_over_confirmed_subscription(
    stock_states: dict[str, str], card_price: str | None, expected: int, is_card: bool
) -> None:
    price: dict[str, bool | str] = {"isAvailable": True, "price": "659\u2009₽"}
    if card_price is not None:
        price["cardPrice"] = card_price
    stock_states[_STOCK_PRICE] = json.dumps(price)
    run = await _run_stock(_stock_body(stock_states))

    assert run.result == MarketplaceProductData(
        name=_STOCK_NAME, price=expected, is_ozon_card_price=is_card
    )


@pytest.mark.asyncio
async def test_available_price_is_independent_of_malformed_cart(
    stock_states: dict[str, str],
) -> None:
    stock_states[_STOCK_CART] = "{"
    stock_states[_STOCK_PRICE] = '{"isAvailable":true,"price":"659\\u2009₽"}'

    run = await _run_stock(_stock_body(stock_states))

    assert run.result == MarketplaceProductData(name=_STOCK_NAME, price=65_900)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("price_widgets", "detail"),
    [
        pytest.param(
            {_STOCK_PRICE: '{"isAvailable":false,"price":"не цена"}'},
            "ValidationError",
            id="invalid-price-with-false",
        ),
        pytest.param(
            {
                _STOCK_PRICE: '{"isAvailable":false,"price":"659\\u2009₽"}',
                "webPrice-extra": '{"isAvailable":false,"price":"659\\u2009₽"}',
            },
            "webPrice ambiguous",
            id="duplicated-price",
        ),
    ],
)
async def test_subscription_does_not_override_invalid_or_ambiguous_price(
    stock_states: dict[str, str], price_widgets: dict[str, str], detail: str
) -> None:
    stock_states.update(price_widgets)

    run = await _run_stock(_stock_body(stock_states))

    assert run.result == _failure(FetchFailureReason.bad_payload, detail)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "replacement", "detail"),
    [
        pytest.param(_STOCK_SKU, {}, "webDetailSKU missing", id="no-sku"),
        pytest.param(
            _STOCK_SKU,
            {
                _STOCK_SKU: '{"copyText":"1"}',
                "webDetailSKU-extra": '{"copyText":"1"}',
            },
            "webDetailSKU ambiguous",
            id="ambiguous-sku",
        ),
        pytest.param(
            _STOCK_SKU,
            {_STOCK_SKU: '{"copyText":"2"}'},
            "article mismatch",
            id="foreign-sku",
        ),
        pytest.param(_STOCK_HEADING, {}, "webProductHeading missing", id="no-heading"),
        pytest.param(
            _STOCK_HEADING,
            {_STOCK_HEADING: '{"title":42}'},
            "ValidationError",
            id="invalid-heading",
        ),
        pytest.param(
            _STOCK_HEADING,
            {
                _STOCK_HEADING: '{"title":"Чай"}',
                "webProductHeading-extra": '{"title":"Чай"}',
            },
            "webProductHeading ambiguous",
            id="ambiguous-heading",
        ),
        pytest.param(_STOCK_CART, {}, "webPrice missing", id="no-cart"),
    ],
)
async def test_subscription_requires_exact_components_and_confirmed_identity(
    stock_states: dict[str, str], key: str, replacement: dict[str, str], detail: str
) -> None:
    del stock_states[key]
    stock_states.update(replacement)

    run = await _run_stock(_stock_body(stock_states))

    assert run.result == _failure(FetchFailureReason.bad_payload, detail)


@pytest.mark.asyncio
async def test_subscription_on_a_similarly_named_widget_is_not_evidence(
    stock_states: dict[str, str],
) -> None:
    stock_states["webAddToCartCompact-synthetic"] = stock_states.pop(_STOCK_CART)

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [(*_BUTTON, "sku"), (*_ACTION, "params", "sku")],
    ids=["button-sku", "action-sku"],
)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(_ABSENT, id="missing"),
        pytest.param(2, id="foreign-integer"),
        pytest.param("2", id="foreign-string"),
        pytest.param(True, id="boolean"),
        pytest.param(1.0, id="integral-float"),
        pytest.param(1.25, id="fraction"),
        pytest.param(" 1 ", id="spaces"),
        pytest.param("01", id="leading-zero"),
    ],
)
async def test_each_subscription_sku_independently_requires_an_exact_match(
    stock_states: dict[str, str], path: tuple[str, ...], value: object
) -> None:
    stock_states[_STOCK_CART] = _edit_subscription(
        stock_states[_STOCK_CART], path, value
    )
    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "exact", "changed"),
    [
        ("behavior", "BEHAVIOR_TYPE_SUBSCRIBE", "behavior_type_subscribe"),
        ("id", "subscribeToStock", "subscribeToStockExtra"),
    ],
)
@pytest.mark.parametrize("edit", ["missing", "changed", "moved"])
async def test_subscription_markers_must_be_exact_and_inside_the_same_action(
    stock_states: dict[str, str], field: str, exact: str, changed: str, edit: str
) -> None:
    raw = stock_states[_STOCK_CART]
    if edit == "changed":
        raw = _edit_subscription(raw, (*_ACTION, field), changed)
    else:
        raw = _edit_subscription(raw, (*_ACTION, field))
        if edit == "moved":
            raw = _edit_subscription(raw, (*_BUTTON, "toCart", field), exact)
    stock_states[_STOCK_CART] = raw

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
async def test_action_markers_cannot_be_assembled_from_two_carts(
    stock_states: dict[str, str],
) -> None:
    raw = stock_states[_STOCK_CART]
    stock_states[_STOCK_CART] = _edit_subscription(raw, (*_ACTION, "id"))
    stock_states["webAddToCart-extra"] = _edit_subscription(raw, (*_ACTION, "behavior"))

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_first", [True, False])
@pytest.mark.parametrize("conflict", ["broken", "foreign", "no-action"])
async def test_one_confirmed_cart_cannot_override_a_conflicting_duplicate(
    stock_states: dict[str, str], valid_first: bool, conflict: str
) -> None:
    valid = stock_states.pop(_STOCK_CART)
    if conflict == "broken":
        other = "{"
    elif conflict == "foreign":
        other = _edit_subscription(valid, (*_ACTION, "params", "sku"), "2")
    else:
        other = _edit_subscription(valid, _ACTION)
    first, second = (valid, other) if valid_first else (other, valid)
    stock_states.update({_STOCK_CART: first, "webAddToCart-extra": second})

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["duplicate-member", "nan"])
async def test_invalid_inner_json_cannot_confirm_subscription(
    stock_states: dict[str, str], defect: str
) -> None:
    raw = stock_states[_STOCK_CART]
    if defect == "duplicate-member":
        # A last-wins decoder would see a valid action.
        raw = raw.replace(
            '"id":"subscribeToStock"', '"id":"buy","id":"subscribeToStock"'
        )
    else:
        raw = raw[:-1] + ',"ignored":NaN}'
    stock_states[_STOCK_CART] = raw

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
async def test_exhausted_json_decoder_nesting_does_not_confirm_subscription(
    stock_states: dict[str, str],
) -> None:
    # CPython 3.14's C decoder can nest beyond the Python recursion limit.
    depth = 100_000
    raw = (
        stock_states[_STOCK_CART][:-1]
        + ',"ignored":'
        + "[" * depth
        + "0"
        + "]" * depth
        + "}"
    )
    with pytest.raises(RecursionError):
        json.loads(raw)
    stock_states[_STOCK_CART] = raw

    run = await _run_stock(_stock_body(stock_states))

    _assert_stock_bad_payload(run.result)


@pytest.mark.asyncio
async def test_invalid_outer_envelope_cannot_confirm_subscription(
    stock_states: dict[str, str],
) -> None:
    body = json.dumps({"widgetStates": stock_states | {"extra-synthetic": 42}}).encode()

    run = await _run_stock(body)

    assert run.result == _failure(FetchFailureReason.bad_payload, "ValidationError")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "unavailable"),
    [
        pytest.param("valid-last", False, id="valid-last-no-price"),
        pytest.param("valid-first", False, id="valid-first-no-price"),
        pytest.param("valid-last", True, id="valid-last-availability-false"),
        pytest.param("identical", False, id="identical-confirmations"),
    ],
)
async def test_repeated_full_cart_key_cannot_confirm_stock_subscription(
    stock_states: dict[str, str], order: str, unavailable: bool
) -> None:
    valid = stock_states.pop(_STOCK_CART)
    if unavailable:
        stock_states[_STOCK_PRICE] = json.dumps(
            {"isAvailable": False, "price": "659\u2009₽"}
        )
    first, second = {
        "valid-last": ("{}", valid),
        "valid-first": (valid, "{}"),
        "identical": (valid, valid),
    }[order]
    body = _stock_body_with_repeated_cart(stock_states, first, second)

    run = await _run_stock(body)

    detail = "isAvailable is false" if unavailable else "webPrice missing"
    assert run.result == _failure(FetchFailureReason.bad_payload, detail)


@pytest.mark.asyncio
async def test_repeated_root_widget_states_cannot_confirm_stock_subscription(
    stock_states: dict[str, str],
) -> None:
    body = _raw_json_object(
        ("widgetStates", b"{}"),
        ("widgetStates", json.dumps(stock_states).encode()),
    )

    run = await _run_stock(body)

    _assert_safe_parse_failure(run, "_UnverifiableProductJSON", body.decode())


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["valid-first", "valid-last", "identical"])
async def test_repeated_full_cart_key_does_not_discard_available_price(
    stock_states: dict[str, str], order: str
) -> None:
    stock_states[_STOCK_PRICE] = _AVAILABLE_PRICE
    valid = stock_states.pop(_STOCK_CART)
    first, second = {
        "valid-last": ("{}", valid),
        "valid-first": (valid, "{}"),
        "identical": (valid, valid),
    }[order]
    repeated = await _run_stock(
        _stock_body_with_repeated_cart(stock_states, first, second)
    )

    assert repeated.result == MarketplaceProductData(
        name=_STOCK_NAME, price=59_900, is_ozon_card_price=True
    )
    assert repeated.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_first", [True, False])
async def test_conflicting_distinct_cart_keys_do_not_discard_available_price(
    stock_states: dict[str, str], valid_first: bool
) -> None:
    stock_states[_STOCK_PRICE] = _AVAILABLE_PRICE
    valid = stock_states.pop(_STOCK_CART)
    foreign = _edit_subscription(valid, (*_ACTION, "params", "sku"), "2")
    first, second = (valid, foreign) if valid_first else (foreign, valid)
    stock_states.update({_STOCK_CART: first, "webAddToCart-extra": second})

    run = await _run_stock(_stock_body(stock_states))

    assert run.result == MarketplaceProductData(
        name=_STOCK_NAME, price=59_900, is_ozon_card_price=True
    )
    assert run.records == []


@pytest.mark.asyncio
async def test_duplicate_unrelated_names_do_not_discard_stock_subscription(
    stock_states: dict[str, str],
) -> None:
    states = _raw_json_object(
        *((key, json.dumps(value).encode()) for key, value in stock_states.items()),
        ("webAddToCartCompact-synthetic", b'"{}"'),
        ("webAddToCartCompact-synthetic", b'"{}"'),
    )
    body = _raw_json_object(
        ("extra-synthetic", b'{"widgetStates":{},"widgetStates":{}}'),
        ("widgetStates", states),
        ("extra-synthetic", b"{}"),
    )

    run = await _run_stock(body)

    _assert_out_of_stock(run.result, _STOCK_NAME)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secondary_input",
    [
        pytest.param(b"[]", id="root-is-array"),
        pytest.param(b"{}", id="no-widget-states"),
        pytest.param(b'{"widgetStates":[]}', id="widget-states-is-array"),
    ],
)
async def test_unverifiable_secondary_envelope_shape_cannot_establish_outcome(
    response_case: _ResponseCase,
    monkeypatch: pytest.MonkeyPatch,
    secondary_input: bytes,
) -> None:
    # The current schema would reject these shapes before the secondary parse.
    # Simulate divergence at that decoder only, leaving schema and cart parsing real.
    body = _stock_body(response_case.states)
    checked: list[bytes] = []

    def decode(raw: str | bytes, **options: Any) -> object:
        if isinstance(raw, bytes):
            checked.append(raw)
            raw = secondary_input
        return json.loads(raw, **options)

    monkeypatch.setattr(ozon_module, "json", SimpleNamespace(loads=decode))

    run = await _run_stock(body)

    assert checked == [body]
    _assert_safe_parse_failure(run, "_UnverifiableProductJSON", body.decode())


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["envelope", "heading"])
@pytest.mark.parametrize(
    "exhausted", [False, True], ids=["decode-error", "recursion-limit"]
)
async def test_failed_secondary_decode_does_not_report_outcome_or_exception_text(
    response_case: _ResponseCase,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    exhausted: bool,
) -> None:
    title = "SYNTHETIC-DECODE-FAILURE-TITLE"
    heading = _json_bytes({"title": title}).decode()
    body = _stock_body(response_case.states | {_STOCK_HEADING: heading})
    checked: list[str | bytes] = []
    blocked_input = body if location == "envelope" else heading
    diagnostic = "SYNTHETIC-DECODER-DIAGNOSTIC"
    error = (
        RecursionError(diagnostic)
        if exhausted
        else json.JSONDecodeError(diagnostic, heading, 0)
    )
    assert diagnostic in str(error)

    def decode(raw: str | bytes, **options: Any) -> object:
        if raw == blocked_input:
            checked.append(raw)
            raise error
        return json.loads(raw, **options)

    monkeypatch.setattr(ozon_module, "json", SimpleNamespace(loads=decode))

    run = await _run_stock(body)

    assert checked == [blocked_input]
    detail = "RecursionError" if exhausted else "JSONDecodeError"
    _assert_safe_parse_failure(
        run, detail, title, diagnostic, str(error), heading, body.decode()
    )


@pytest.mark.asyncio
async def test_subscription_decode_failure_logs_context_without_body_or_decoder_error(
    stock_states: dict[str, str],
) -> None:
    fake_secret = "SYNTHETIC-SENSITIVE-CART-FIELD"
    broken = stock_states[_STOCK_CART][:-1] + f',"private":"{fake_secret}",}}'
    with pytest.raises(json.JSONDecodeError) as decoder:
        json.loads(broken)
    stock_states[_STOCK_CART] = broken
    body = _stock_body(stock_states)

    run = await _run_stock(body)

    assert run.result == _failure(FetchFailureReason.bad_payload, "webPrice missing")
    assert [(r["level"].name, r["message"]) for r in run.records] == [
        ("ERROR", "Ozon article 1: webPrice missing")
    ]
    channels = (str(run.result.model_dump()), repr(run.records))
    for sensitive in (fake_secret, broken, body.decode(), str(decoder.value)):
        assert all(sensitive not in channel for channel in channels)
    assert run.records[0]["exception"] is None
