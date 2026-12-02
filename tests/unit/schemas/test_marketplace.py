"""Unit tests for app.schemas.marketplace.

All tests are pure: no I/O, no network, no database, no asyncio. They
validate pydantic model behaviour only.
"""

import typing
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from datetime import timezone

import pytest
from pydantic import ValidationError

from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.schemas.marketplace import MarketplaceFetchResult
from app.schemas.marketplace import MarketplaceProductData


def test_product_fetched_at_optional_and_timezone_normalized() -> None:
    assert MarketplaceProductData(name="Item", price=1).fetched_at is None
    assert (
        MarketplaceProductData(name="Item", price=1, fetched_at=None).fetched_at is None
    )
    offset = timezone(timedelta(hours=3))
    observed = datetime(2026, 11, 14, 12, 0, tzinfo=offset)
    product = MarketplaceProductData(name="Item", price=1, fetched_at=observed)
    assert product.fetched_at == datetime(2026, 11, 14, 9, 0, tzinfo=UTC)
    assert product.fetched_at is not None and product.fetched_at.tzinfo is UTC


def test_product_fetched_at_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError):
        MarketplaceProductData(name="Item", price=1, fetched_at=datetime(2026, 1, 1))  # noqa: DTZ001


def test_failure_fetched_at_is_optional_and_normalized_to_utc() -> None:
    reason = FetchFailureReason.out_of_stock
    assert MarketplaceFetchFailure(reason=reason).fetched_at is None
    assert MarketplaceFetchFailure(reason=reason, fetched_at=None).fetched_at is None

    received = datetime(2026, 11, 14, 12, tzinfo=timezone(timedelta(hours=3)))
    failure = MarketplaceFetchFailure(reason=reason, fetched_at=received)
    assert failure.fetched_at == datetime(2026, 11, 14, 9, tzinfo=UTC)
    assert failure.fetched_at is not None and failure.fetched_at.tzinfo is UTC


def test_failure_fetched_at_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError) as exc:
        MarketplaceFetchFailure(
            reason=FetchFailureReason.out_of_stock,
            fetched_at=datetime(2026, 11, 14),  # noqa: DTZ001
        )
    assert exc.value.errors()[0]["loc"] == ("fetched_at",)
    assert exc.value.errors()[0]["type"] == "timezone_aware"


# Reference set of (member name, member value) pairs per PROJECT.md section
# 2.6. A flat set of bare values would miss a swap between two existing
# values (name diverges from its own value while the overall value set is
# unchanged) - see the mutation demonstration in the ticket report.
_EXPECTED_REASON_MEMBERS = frozenset(
    {
        ("not_found", "not_found"),
        ("blocked", "blocked"),
        ("transport_error", "transport_error"),
        ("bad_payload", "bad_payload"),
        ("out_of_stock", "out_of_stock"),
    }
)


def test_fetch_failure_reason_members_match_reference() -> None:
    """Exactly five members, values equal to names - catches an extra
    member, a missing member, and a name/value mismatch alike (AC1)."""
    actual = frozenset((member.name, member.value) for member in FetchFailureReason)
    assert actual == _EXPECTED_REASON_MEMBERS


def test_fetch_failure_reason_members_mapping_has_no_alias() -> None:
    """`__members__` includes aliases, unlike plain iteration over the enum
    class. Measured: adding `banned = "blocked"` as a sixth name leaves
    `list(FetchFailureReason)` at five members (`Enum` iteration skips
    aliases) while `FetchFailureReason.__members__` grows to six keys, so
    the pair-based test above stays green under that exact mutation. This
    guard compares the name set from `__members__` and catches it (Minor 1,
    PAB-012)."""
    expected_names = frozenset(name for name, _ in _EXPECTED_REASON_MEMBERS)
    assert frozenset(FetchFailureReason.__members__) == expected_names


def test_fetch_failure_reason_str_yields_bare_value() -> None:
    """`StrEnum` gives the bare value in `str()`, unlike `str, Enum`. This
    is what ends up in the `reason` field of a structured log record."""
    assert str(FetchFailureReason.blocked) == "blocked"


def test_marketplace_fetch_failure_rejects_extra_field() -> None:
    """`extra="forbid"` rejects an unknown field with a `ValidationError`
    of type `extra_forbidden` (AC2)."""
    with pytest.raises(ValidationError) as exc_info:
        MarketplaceFetchFailure(reason=FetchFailureReason.blocked, unknown="x")  # type: ignore[call-arg]

    assert exc_info.value.errors()[0]["type"] == "extra_forbidden"


def test_marketplace_fetch_failure_rejects_reassignment() -> None:
    """`frozen=True` rejects attribute reassignment with a `ValidationError`
    of type `frozen_instance` - a distinct error from `extra_forbidden`
    (AC2)."""
    failure = MarketplaceFetchFailure(reason=FetchFailureReason.blocked)

    with pytest.raises(ValidationError) as exc_info:
        failure.reason = FetchFailureReason.not_found  # type: ignore[misc]

    assert exc_info.value.errors()[0]["type"] == "frozen_instance"


@pytest.mark.parametrize("reason", list(FetchFailureReason))
def test_marketplace_fetch_failure_accepts_every_reason(
    reason: FetchFailureReason,
) -> None:
    """Every one of the five enum members is a valid `reason` (AC3)."""
    failure = MarketplaceFetchFailure(reason=reason)
    assert failure.reason is reason


def test_marketplace_fetch_failure_rejects_reason_outside_enum() -> None:
    """A value not in `FetchFailureReason` is rejected with a `ValidationError`
    of type `enum` (AC3)."""
    with pytest.raises(ValidationError) as exc_info:
        MarketplaceFetchFailure(reason="not_a_real_reason")  # type: ignore[arg-type]

    assert exc_info.value.errors()[0]["type"] == "enum"


def test_marketplace_fetch_failure_detail_defaults_to_none() -> None:
    """`detail` is optional and absent by default."""
    failure = MarketplaceFetchFailure(reason=FetchFailureReason.transport_error)
    assert failure.detail is None


def test_marketplace_fetch_failure_detail_stores_given_text() -> None:
    """`detail` stores the log-facing text when provided."""
    failure = MarketplaceFetchFailure(
        reason=FetchFailureReason.bad_payload, detail="unexpected schema"
    )
    assert failure.detail == "unexpected schema"


def test_marketplace_fetch_failure_detail_accepts_max_length() -> None:
    """500 characters is the documented limit and is accepted as-is
    (Minor 2, PAB-012)."""
    failure = MarketplaceFetchFailure(
        reason=FetchFailureReason.blocked, detail="x" * 500
    )
    assert failure.detail == "x" * 500


def test_marketplace_fetch_failure_detail_rejects_over_max_length() -> None:
    """One character over the limit is rejected with `string_too_long`.
    Measured: without this test, removing `Field(max_length=500)` passes
    the whole suite silently (Minor 2, PAB-012)."""
    with pytest.raises(ValidationError) as exc_info:
        MarketplaceFetchFailure(reason=FetchFailureReason.blocked, detail="x" * 501)

    assert exc_info.value.errors()[0]["type"] == "string_too_long"


def test_fetch_result_alias_composition_matches_expected_members() -> None:
    """Runtime guard on the actual union composition behind the PEP 695
    alias. `typing.get_args` applied to the alias's lazily-evaluated
    `__value__` returns the union members. Measured: `type
    MarketplaceFetchResult = object` leaves the two accepts-tests below
    green (an `object` annotation rejects nothing at runtime) and passes
    `mypy --strict`; this guard catches it because `get_args` on a bare
    `object` returns an empty tuple, which does not match the expected set
    (Minor 3, PAB-012)."""
    args = typing.get_args(MarketplaceFetchResult.__value__)
    expected = frozenset({MarketplaceProductData, MarketplaceFetchFailure})
    assert frozenset(args) == expected


def test_fetch_result_alias_accepts_product_data() -> None:
    """`MarketplaceFetchResult` accepts `MarketplaceProductData` - checked
    both at runtime and, via the variable annotation below, under
    `mypy --strict` (AC4)."""
    value: MarketplaceFetchResult = MarketplaceProductData(name="Kettle", price=199900)
    assert isinstance(value, MarketplaceProductData)


def test_fetch_result_alias_accepts_fetch_failure() -> None:
    """`MarketplaceFetchResult` accepts `MarketplaceFetchFailure` - checked
    both at runtime and, via the variable annotation below, under
    `mypy --strict` (AC4)."""
    value: MarketplaceFetchResult = MarketplaceFetchFailure(
        reason=FetchFailureReason.blocked
    )
    assert isinstance(value, MarketplaceFetchFailure)


def test_marketplace_product_data_accepts_valid_payload() -> None:
    """Pre-existing model, untouched by this ticket - covered here only
    because the coverage gate (AC8) scopes the whole file."""
    product = MarketplaceProductData(name="Kettle", price=199900)
    assert product.is_ozon_card_price is False
    assert product.name == "Kettle"
    assert product.price == 199900


@pytest.mark.parametrize("source", [False, True])
def test_marketplace_product_data_keeps_explicit_card_price_source(
    source: bool,
) -> None:
    product = MarketplaceProductData(
        name="Kettle", price=199900, is_ozon_card_price=source
    )

    assert product.is_ozon_card_price is source


@pytest.mark.parametrize("source", ["false", 1, None])
def test_marketplace_product_data_rejects_non_boolean_price_source(
    source: object,
) -> None:
    with pytest.raises(ValidationError) as exc:
        MarketplaceProductData.model_validate(
            {"name": "Kettle", "price": 199900, "is_ozon_card_price": source}
        )

    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [
        (("is_ozon_card_price",), "bool_type")
    ]


def test_marketplace_product_data_rejects_extra_field() -> None:
    """Pre-existing `extra="forbid"` behaviour, exercised for the same
    coverage-scope reason as above."""
    with pytest.raises(ValidationError) as exc_info:
        MarketplaceProductData(name="Kettle", price=199900, unknown="x")  # type: ignore[call-arg]

    assert exc_info.value.errors()[0]["type"] == "extra_forbidden"


def test_marketplace_product_data_accepts_price_at_int4_max() -> None:
    """`price` equal to the int4 maximum (2_147_483_647) - the type of the
    `current_price`/`previous_price`/`target_price` columns - is accepted
    (PAB-064, AC8, Minor 1 PAB-014)."""
    product = MarketplaceProductData(name="Kettle", price=2_147_483_647)
    assert product.price == 2_147_483_647


def test_marketplace_product_data_rejects_price_above_int4_max() -> None:
    """One kopeck above the int4 maximum is rejected with a `ValidationError`
    of type `less_than_equal`, before the value could reach the database and
    fail on the driver instead (PAB-064, AC8)."""
    with pytest.raises(ValidationError) as exc_info:
        MarketplaceProductData(name="Kettle", price=2_147_483_648)

    assert exc_info.value.errors()[0]["type"] == "less_than_equal"
