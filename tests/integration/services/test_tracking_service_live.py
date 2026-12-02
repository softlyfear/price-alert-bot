"""TrackingService against isolated file-backed SQLite.

The SAVEPOINT-per-insert design only means something on a real database:
whether the transaction stays usable after a caught ``IntegrityError`` and
whether the constraints really fire cannot be shown on mocks. Isolation comes
from the ``db_session`` fixture (``tests/integration/conftest.py``).

The marketplace client is replaced by a recording factory: these tests are about the
database, and the marketplace boundary is covered by the client's own tests.
"""

from __future__ import annotations

import itertools
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from typing import Any
from typing import cast
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import DuplicateAlertError
from app.domain.exceptions import ProductLimitExceededError
from app.domain.exceptions import TargetEqualsCurrentPriceError
from app.models.alert import Alert
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.models.product import Product
from app.models.user import User
from app.repositories.alert import AlertRepository
from app.repositories.product import ProductRepository
from app.repositories.user import UserRepository
from app.schemas.marketplace import MarketplaceProductData
from app.services.base_client import BaseMarketplaceClient
from app.services.notification import NotificationService
from app.services.price_service import PriceService
from app.services.tracking import TrackingService

pytestmark = pytest.mark.asyncio

_WB = Marketplace.wb
_tg_ids = itertools.count(700_000_001)
_articles = itertools.count(5_000_001)


class _CountingClient(BaseMarketplaceClient):
    def __init__(self, result: MarketplaceProductData | None = None) -> None:
        self.fetches = 0
        self.result = result or MarketplaceProductData(name="Live item", price=15_000)

    async def get_product_data(self, article: int) -> MarketplaceProductData:
        self.fetches += 1
        return self.result


def _service(
    session: AsyncSession, *, limit: int = 50, client: _CountingClient | None = None
) -> TrackingService:
    fake = client or _CountingClient()
    return TrackingService(
        session=session,
        http_client=httpx.AsyncClient(),
        client_factory=lambda _marketplace, _http: fake,
        max_products_per_user=limit,
    )


async def _counts_for_user(session: AsyncSession, tg_user_id: int) -> tuple[int, int]:
    user_id = (
        await session.execute(select(User.id).where(User.tg_user_id == tg_user_id))
    ).scalar_one()
    products = (
        await session.execute(
            select(func.count()).select_from(Product).where(Product.user_id == user_id)
        )
    ).scalar_one()
    alerts = (
        await session.execute(
            select(func.count()).select_from(Alert).where(Alert.user_id == user_id)
        )
    ).scalar_one()
    return products, alerts


async def _add(
    service: TrackingService,
    tg_user_id: int,
    article: int,
    *,
    target: int = 9_000,
    name: str = "Live item",
    price: int = 15_000,
    price_fetched_at: datetime | None = None,
) -> Alert:
    return await service.add_tracking(
        tg_user_id,
        _WB,
        article,
        name,
        price,
        target,
        price_fetched_at=price_fetched_at,
    )


async def _stored_stamp(session: AsyncSession, product_id: int) -> datetime | None:
    return (
        await session.execute(
            select(Product.price_fetched_at).where(Product.id == product_id)
        )
    ).scalar_one()


async def test_add_tracking_persists_product_and_active_below_alert(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)

    alert = await _add(
        _service(db_session), tg, article, target=9_000, name="Кроссовки", price=15_000
    )

    assert alert.is_active is True
    assert alert.direction is AlertDirection.below
    assert alert.target_price == 9_000
    assert alert.triggered_at is None
    product = (
        await db_session.execute(select(Product).where(Product.id == alert.product_id))
    ).scalar_one()
    assert (product.marketplace, product.article) == (_WB, article)
    assert (product.product_name, product.current_price) == ("Кроссовки", 15_000)
    user = (
        await db_session.execute(select(User).where(User.tg_user_id == tg))
    ).scalar_one()
    assert product.user_id == user.id
    assert alert.user_id == user.id


async def test_second_threshold_reuses_product_without_overwriting_it(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=9_000, name="First", price=15_000)

    second = await _add(service, tg, article, target=8_000, name="Other", price=1)

    assert second.product_id == first.product_id
    assert await _counts_for_user(db_session, tg) == (1, 2)
    product = (
        await db_session.execute(select(Product).where(Product.id == first.product_id))
    ).scalar_one()
    assert (product.product_name, product.current_price) == ("First", 15_000)


@pytest.mark.parametrize(
    ("is_card", "preview_price"),
    [(True, 47_100), (False, 49_500)],
    ids=["card-price", "regular-price"],
)
async def test_ozon_preview_and_reusing_the_product_keep_both_stored_prices(
    db_session: AsyncSession, is_card: bool, preview_price: int
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    observed_at = datetime(2026, 12, 1, 10, tzinfo=UTC)
    client = _CountingClient(
        MarketplaceProductData(
            name="Fresh Ozon item", price=preview_price, is_ozon_card_price=is_card
        )
    )
    marketplace = Marketplace.ozon
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: pytest.fail(str(request.url)))
    ) as http:
        service = TrackingService(
            db_session, http, lambda _marketplace, _http: client, 50
        )
        first = await service.add_tracking(
            tg,
            marketplace,
            article,
            "Saved Ozon item",
            50_000,
            40_000,
            price_fetched_at=observed_at,
        )
        await db_session.execute(
            update(Product)
            .where(Product.id == first.product_id)
            .values(previous_price=52_000)
        )
        await db_session.commit()
        stored = select(Product.current_price, Product.previous_price).where(
            Product.id == first.product_id
        )

        assert (await db_session.execute(stored)).one() == (50_000, 52_000)
        result = await service.preview(tg, marketplace, article)
        assert isinstance(result, MarketplaceProductData)
        assert (result.price, result.is_ozon_card_price) == (preview_price, is_card)
        assert (await db_session.execute(stored)).one() == (50_000, 52_000)
        assert await _counts_for_user(db_session, tg) == (1, 1)
        await db_session.commit()

        extra = await service.add_tracking(
            tg,
            marketplace,
            article,
            result.name,
            result.price,
            45_000,
            price_fetched_at=observed_at,
        )
        await db_session.commit()

        assert extra.product_id == first.product_id
        assert await _counts_for_user(db_session, tg) == (1, 2)
        assert (await db_session.execute(stored)).one() == (50_000, 52_000)
        assert client.fetches == 1


async def test_duplicate_alert_raises_and_the_transaction_stays_usable(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    await _add(service, tg, article, target=9_000)

    with pytest.raises(DuplicateAlertError):
        await _add(service, tg, article, target=9_000)

    # The same session still executes statements and commits ...
    assert await _counts_for_user(db_session, tg) == (1, 1)
    await db_session.commit()
    # ... and the user row registered before the duplicate survived.
    users = (
        await db_session.execute(select(func.count()).where(User.tg_user_id == tg))
    ).scalar_one()
    assert users == 1


async def _first_call_sees_nothing(
    monkeypatch: pytest.MonkeyPatch, owner: type, method: str, empty: Any
) -> None:
    """Make the first call of ``owner.method`` return ``empty``, later ones real."""
    real = cast(Callable[..., Awaitable[Any]], getattr(owner, method))
    calls: list[None] = []

    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        if len(calls) == 1:
            return empty
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, wrapper)


async def test_alert_race_is_translated_to_duplicate_error_not_integrity_error(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-check blind (a concurrent request committed in the gap): the
    unique constraint fires inside the SAVEPOINT and is reported as a duplicate."""
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    await _add(service, tg, article, target=9_000)
    await _first_call_sees_nothing(
        monkeypatch, AlertRepository, "get_by_user_and_product", []
    )

    with pytest.raises(DuplicateAlertError) as excinfo:
        await _add(service, tg, article, target=9_000)

    assert isinstance(excinfo.value.__cause__, IntegrityError)
    assert await _counts_for_user(db_session, tg) == (1, 1)
    await db_session.commit()


async def test_product_race_reuses_the_winning_row(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=9_000, name="Winner", price=15_000)
    await _first_call_sees_nothing(
        monkeypatch, ProductRepository, "get_by_article_and_user", None
    )

    second = await _add(service, tg, article, target=8_000, name="Loser", price=2)

    assert second.product_id == first.product_id
    assert await _counts_for_user(db_session, tg) == (1, 2)
    product = (
        await db_session.execute(select(Product).where(Product.id == first.product_id))
    ).scalar_one()
    assert product.product_name == "Winner"
    await db_session.commit()


_STAMP = datetime(2026, 10, 21, 11, 5, tzinfo=UTC)
_OLD_STAMP = datetime(2026, 10, 20, 8, 0, tzinfo=UTC)


async def test_new_product_gets_the_given_price_fetched_at(
    db_session: AsyncSession,
) -> None:
    alert = await _add(
        _service(db_session), next(_tg_ids), next(_articles), price_fetched_at=_STAMP
    )

    assert await _stored_stamp(db_session, alert.product_id) == _STAMP


async def test_new_product_without_a_stamp_stores_null(
    db_session: AsyncSession,
) -> None:
    alert = await _add(_service(db_session), next(_tg_ids), next(_articles))

    assert await _stored_stamp(db_session, alert.product_id) is None


@pytest.mark.parametrize("given", [None, _STAMP])
async def test_existing_product_keeps_its_stamp_and_gets_the_threshold(
    db_session: AsyncSession, given: datetime | None
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=9_000, price_fetched_at=_OLD_STAMP)

    second = await _add(service, tg, article, target=8_000, price_fetched_at=given)

    assert second.product_id == first.product_id
    assert await _counts_for_user(db_session, tg) == (1, 2)
    assert await _stored_stamp(db_session, first.product_id) == _OLD_STAMP


async def test_product_race_loser_does_not_overwrite_the_winners_stamp(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=9_000, price_fetched_at=_OLD_STAMP)
    await _first_call_sees_nothing(
        monkeypatch, ProductRepository, "get_by_article_and_user", None
    )

    await _add(service, tg, article, target=8_000, price_fetched_at=_STAMP)

    assert await _stored_stamp(db_session, first.product_id) == _OLD_STAMP


async def _stored_initial(session: AsyncSession, product_id: int) -> int | None:
    return (
        await session.execute(
            select(Product.initial_price).where(Product.id == product_id)
        )
    ).scalar_one()


async def test_new_product_initial_price_equals_the_given_current_price(
    db_session: AsyncSession,
) -> None:
    alert = await _add(
        _service(db_session), next(_tg_ids), next(_articles), price=13_579
    )

    assert await _stored_initial(db_session, alert.product_id) == 13_579


async def test_second_threshold_keeps_the_initial_price(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=9_000, price=15_000)

    second = await _add(service, tg, article, target=20_000, price=18_000)

    assert second.product_id == first.product_id
    assert await _counts_for_user(db_session, tg) == (1, 2)
    assert await _stored_initial(db_session, first.product_id) == 15_000


async def test_product_race_loser_does_not_overwrite_the_winners_initial_price(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=9_000, price=15_000)
    await _first_call_sees_nothing(
        monkeypatch, ProductRepository, "get_by_article_and_user", None
    )

    await _add(service, tg, article, target=8_000, price=2_000)

    assert await _stored_initial(db_session, first.product_id) == 15_000


async def test_foreign_key_violation_on_alert_is_not_reported_as_duplicate(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A product deleted by a concurrent transaction after the lookup: the
    alert insert hits the FK, which is not a duplicate and must surface as is."""
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    vanished = Product(id=2_000_000_000, user_id=1, marketplace=_WB, article=article)

    async def lookup(self: Any, *args: Any, **kwargs: Any) -> Product:
        return vanished

    monkeypatch.setattr(ProductRepository, "get_by_article_and_user", lookup)

    with pytest.raises(IntegrityError) as excinfo:
        await _add(service, tg, article)

    assert "foreign key" in str(excinfo.value).lower()
    # The SAVEPOINT was rolled back: the session is usable, the user row stays.
    assert await _counts_for_user(db_session, tg) == (0, 0)
    await db_session.commit()


async def test_foreign_key_violation_on_product_is_not_masked_as_a_race(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)

    async def ghost_user(self: Any, tg_user_id: int) -> tuple[User, bool]:
        return User(id=2_000_000_000, tg_user_id=tg_user_id), True

    monkeypatch.setattr(UserRepository, "get_or_create_by_tg_id", ghost_user)

    with pytest.raises(IntegrityError) as excinfo:
        await _add(service, tg, article)

    assert "foreign key" in str(excinfo.value).lower()
    leftovers = (
        await db_session.execute(
            select(func.count()).select_from(Product).where(Product.article == article)
        )
    ).scalar_one()
    assert leftovers == 0
    await db_session.commit()


async def test_another_user_adding_the_same_article_gets_separate_rows(
    db_session: AsyncSession,
) -> None:
    tg_a, tg_b, article = next(_tg_ids), next(_tg_ids), next(_articles)
    service = _service(db_session)
    alert_a = await _add(service, tg_a, article, target=9_000)

    alert_b = await _add(service, tg_b, article, target=9_000)

    assert alert_b.product_id != alert_a.product_id
    assert alert_b.user_id != alert_a.user_id
    assert await _counts_for_user(db_session, tg_a) == (1, 1)
    assert await _counts_for_user(db_session, tg_b) == (1, 1)


async def test_limit_counts_only_the_callers_products(
    db_session: AsyncSession,
) -> None:
    tg_a, tg_b = next(_tg_ids), next(_tg_ids)
    service = _service(db_session, limit=2)
    await _add(service, tg_a, next(_articles))
    await _add(service, tg_a, next(_articles))

    # Another user is not affected by A reaching the limit.
    await _add(service, tg_b, next(_articles))

    with pytest.raises(ProductLimitExceededError) as excinfo:
        await _add(service, tg_a, next(_articles))

    assert excinfo.value.limit == 2
    assert await _counts_for_user(db_session, tg_a) == (2, 2)


async def test_at_limit_another_threshold_on_a_counted_product_is_allowed(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session, limit=1)
    await _add(service, tg, article, target=9_000)

    await _add(service, tg, article, target=8_000)

    assert await _counts_for_user(db_session, tg) == (1, 2)


async def test_preview_at_limit_refuses_before_any_marketplace_request(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    client = _CountingClient()
    service = _service(db_session, limit=1, client=client)
    await _add(service, tg, next(_articles))

    with pytest.raises(ProductLimitExceededError):
        await service.preview(tg, _WB, next(_articles))

    assert client.fetches == 0


async def test_preview_does_not_register_the_user_and_returns_the_client_result(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    client = _CountingClient()
    service = _service(db_session, client=client)

    result = await service.preview(tg, _WB, next(_articles))

    assert result == MarketplaceProductData(name="Live item", price=15_000)
    assert client.fetches == 1
    users = (
        await db_session.execute(select(func.count()).where(User.tg_user_id == tg))
    ).scalar_one()
    assert users == 0


async def test_below_and_above_alerts_with_the_same_target_coexist(
    db_session: AsyncSession,
) -> None:
    """``direction`` is part of ``uq_alerts_user_product_logic`` (PAB-072)."""
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    below = await _add(service, tg, article, target=9_000, price=15_000)

    above = await _add(service, tg, article, target=9_000, price=5_000)

    assert (below.direction, above.direction) == (
        AlertDirection.below,
        AlertDirection.above,
    )
    assert above.product_id == below.product_id
    assert await _counts_for_user(db_session, tg) == (1, 2)
    await db_session.commit()


async def test_duplicate_above_alert_raises_and_the_transaction_stays_usable(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session)
    first = await _add(service, tg, article, target=20_000, price=15_000)

    with pytest.raises(DuplicateAlertError):
        await _add(service, tg, article, target=20_000, price=15_000)

    assert first.direction is AlertDirection.above
    assert await _counts_for_user(db_session, tg) == (1, 1)


async def test_equal_threshold_is_rejected_before_anything_is_written(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    client = _CountingClient()

    with pytest.raises(TargetEqualsCurrentPriceError):
        await _add(
            _service(db_session, client=client),
            tg,
            article,
            target=15_000,
            price=15_000,
        )

    users = (
        await db_session.execute(select(func.count()).where(User.tg_user_id == tg))
    ).scalar_one()
    assert users == 0
    assert client.fetches == 0


async def _set_limit(session: AsyncSession, tg_user_id: int, limit: int | None) -> None:
    """Direct UPDATE, as the customer does it by hand."""
    await session.execute(
        text("UPDATE users SET product_limit = :limit WHERE tg_user_id = :tg"),
        {"limit": limit, "tg": tg_user_id},
    )
    session.expunge_all()  # force the next read to hit the database


async def test_personal_limit_below_global_rejects_the_third_product(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    service = _service(db_session, limit=50)
    await _add(service, tg, next(_articles))
    await _set_limit(db_session, tg, 2)
    await _add(service, tg, next(_articles))

    with pytest.raises(ProductLimitExceededError) as excinfo:
        await _add(service, tg, next(_articles))

    assert excinfo.value.limit == 2
    assert await _counts_for_user(db_session, tg) == (2, 2)


async def test_personal_limit_above_global_admits_more_products(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    service = _service(db_session, limit=1)
    await _add(service, tg, next(_articles))
    await _set_limit(db_session, tg, 3)

    await _add(service, tg, next(_articles))
    await _add(service, tg, next(_articles))

    assert await _counts_for_user(db_session, tg) == (3, 3)


async def test_null_personal_limit_falls_back_to_the_global_one(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    service = _service(db_session, limit=1)
    await _add(service, tg, next(_articles))
    await _set_limit(db_session, tg, None)

    with pytest.raises(ProductLimitExceededError) as excinfo:
        await _add(service, tg, next(_articles))

    assert excinfo.value.limit == 1


async def test_at_personal_limit_another_threshold_on_a_counted_product_is_allowed(
    db_session: AsyncSession,
) -> None:
    tg, article = next(_tg_ids), next(_articles)
    service = _service(db_session, limit=50)
    await _add(service, tg, article, target=9_000)
    await _set_limit(db_session, tg, 1)

    await _add(service, tg, article, target=8_000)

    assert await _counts_for_user(db_session, tg) == (1, 2)


async def test_product_limit_creates_the_user_and_sees_a_direct_update(
    db_session: AsyncSession,
) -> None:
    """Help's limit read is the first users row, before any product is added."""
    tg = next(_tg_ids)
    service = _service(db_session, limit=50)

    assert await service.product_limit(tg) == 50
    created = (
        await db_session.execute(select(User).where(User.tg_user_id == tg))
    ).scalar_one()
    assert created.product_limit is None

    await _set_limit(db_session, tg, 7)
    assert await service.product_limit(tg) == 7

    other = next(_tg_ids)
    assert await service.product_limit(other) == 50
    other_row = (
        await db_session.execute(select(User).where(User.tg_user_id == other))
    ).scalar_one()
    assert other_row.product_limit is None


async def test_product_limit_sees_a_row_created_with_a_personal_limit(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    await db_session.execute(
        text("INSERT INTO users (tg_user_id, product_limit) VALUES (:tg, 9)"),
        {"tg": tg},
    )

    assert await _service(db_session, limit=50).product_limit(tg) == 9


async def test_preview_at_personal_limit_refuses_without_a_marketplace_request(
    db_session: AsyncSession,
) -> None:
    tg = next(_tg_ids)
    client = _CountingClient()
    service = _service(db_session, limit=50, client=client)
    await _add(service, tg, next(_articles))
    await _set_limit(db_session, tg, 1)

    with pytest.raises(ProductLimitExceededError) as excinfo:
        await service.preview(tg, _WB, next(_articles))

    assert excinfo.value.limit == 1
    assert client.fetches == 0


async def test_adding_an_unavailable_product_stores_no_price_and_the_status(
    db_session: AsyncSession,
) -> None:
    """PAB-136: a product with no price is tracked with the chosen direction.

    Nothing is invented: no price, no initial price, no freshness stamp, and
    the persisted status keeps the card honest until the first success.
    """
    tg, article = next(_tg_ids), next(_articles)

    alert = await TrackingService(
        session=db_session,
        http_client=cast(httpx.AsyncClient, None),
        client_factory=lambda _m, _h: _CountingClient(),
        max_products_per_user=50,
    ).add_tracking(
        tg,
        _WB,
        article,
        "Без наличия",
        0,
        9_000,
        price_fetched_at=None,
        direction=AlertDirection.above,
    )

    product = (
        await db_session.execute(select(Product).where(Product.id == alert.product_id))
    ).scalar_one()
    assert alert.direction is AlertDirection.above
    assert alert.is_active is True
    assert (product.current_price, product.initial_price) == (0, None)
    assert product.price_fetched_at is None
    assert product.last_failure is ProductFailure.out_of_stock


async def test_first_success_of_a_product_added_without_a_price_fills_it_in(
    db_session: AsyncSession,
) -> None:
    """PAB-136: the first successful check installs the price, clears the
    status, and leaves the initial price empty because it was never observed."""
    tg, article = next(_tg_ids), next(_articles)
    service = TrackingService(
        session=db_session,
        http_client=cast(httpx.AsyncClient, None),
        client_factory=lambda _m, _h: _CountingClient(),
        max_products_per_user=50,
    )
    alert = await service.add_tracking(
        tg,
        _WB,
        article,
        "Без наличия",
        0,
        9_000,
        price_fetched_at=None,
        direction=AlertDirection.above,
    )
    notifications = MagicMock(spec=NotificationService)
    notifications.send_alert.return_value = None
    price_service = PriceService(
        notification_service=cast(NotificationService, notifications),
        product_repo_factory=ProductRepository,
        alert_repo_factory=AlertRepository,
        user_repo_factory=UserRepository,
        client_factory=lambda _m, _h: _CountingClient(),
        http_client=cast(httpx.AsyncClient, None),
        alert_cooldown_seconds=86_400,
    )

    failure = await price_service.apply_result(
        alert.product_id,
        MarketplaceProductData(name="Без наличия", price=15_000),
        db_session,
    )

    assert failure is None
    row = (
        await db_session.execute(select(Product).where(Product.id == alert.product_id))
    ).scalar_one()
    assert (row.current_price, row.previous_price) == (15_000, 0)
    assert row.initial_price is None
    assert row.last_failure is None
    assert row.price_fetched_at is not None
    notifications.send_alert.assert_awaited()


async def test_inference_path_with_a_zero_price_keeps_the_legacy_row_shape(
    db_session: AsyncSession,
) -> None:
    """PAB-136: `no_price` is an explicit flag, so the inference path keeps its
    old shape even for a zero price (no bot caller sends that combination)."""
    tg, article = next(_tg_ids), next(_articles)

    alert = await _add(_service(db_session), tg, article, target=5_000, price=0)

    product = (
        await db_session.execute(select(Product).where(Product.id == alert.product_id))
    ).scalar_one()
    assert alert.direction is AlertDirection.above
    assert (product.current_price, product.initial_price) == (0, 0)
    assert product.last_failure is None
