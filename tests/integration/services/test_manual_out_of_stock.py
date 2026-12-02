"""Personal stock marks through the application services on file SQLite."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock
from unittest.mock import call

import httpx
import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.services.notification as notification_module
import app.services.price_service as price_module
import app.services.tracking as tracking_module
from app.core.database import create_sqlite_engine
from app.models.alert import Alert
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.models.product import Product
from app.models.user import User
from app.repositories.alert import AlertRepository
from app.repositories.product import ProductRepository
from app.repositories.user import UserRepository
from app.scheduler import run_price_check_pass
from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.schemas.marketplace import MarketplaceFetchResult
from app.schemas.marketplace import MarketplaceProductData
from app.schemas.marketplace import WbSizeData
from app.services.base_client import BaseMarketplaceClient
from app.services.notification import NotificationService
from app.services.ozon_client import OzonClient
from app.services.ozon_client import OzonReply
from app.services.price_service import PriceRefresher
from app.services.price_service import PriceService
from app.services.price_service import RefreshFailure
from app.services.price_service import RefreshLimiter
from app.services.price_service import RefreshReport
from app.services.tracking import ProductCard
from app.services.tracking import TrackingService
from tests.integration.repositories.conftest import make_alert
from tests.integration.repositories.conftest import make_user
from tests.unit.ozon_stubs import FakeOzonSession
from tests.unit.ozon_stubs import StubOzonAccess

pytestmark = pytest.mark.asyncio

_OWNER = 100
_OTHER = 200
_ARTICLE = 123
_INITIAL = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
_FIRST_MARK = datetime(2026, 11, 25, 10, 1, tzinfo=UTC)
_FIRST_START = datetime(2026, 11, 25, 10, 2, tzinfo=UTC)
_MARK = datetime(2026, 11, 25, 10, 3, 0, 123456, tzinfo=UTC)
_FIRST_RECEIPT = datetime(2026, 11, 25, 10, 4, tzinfo=UTC)
_SECOND_START = datetime(2026, 11, 25, 10, 5, tzinfo=UTC)
_SECOND_RECEIPT = datetime(2026, 11, 25, 10, 6, tzinfo=UTC)
_AFTER_COOLDOWN = datetime(2026, 11, 25, 11, 4, tzinfo=UTC)


@dataclass
class _Clock:
    value: datetime = _INITIAL

    def now(self, tz: object) -> datetime:
        assert tz is UTC
        return self.value


@dataclass
class _Run:
    sessions: async_sessionmaker[AsyncSession]
    http: httpx.AsyncClient
    clock: _Clock
    client: MagicMock
    bot: MagicMock
    prices: PriceService

    def client_for(
        self, _marketplace: Marketplace, _http: httpx.AsyncClient
    ) -> BaseMarketplaceClient:
        return cast(BaseMarketplaceClient, self.client)

    async def change(
        self, tg_user_id: int, product_id: int, *, undo: datetime | None = None
    ) -> ProductCard | None:
        async with self.sessions() as session:
            service = TrackingService(session, self.http, self.client_for, 50)
            if undo is None:
                card = await service.mark_product_out_of_stock(tg_user_id, product_id)
            else:
                card = await service.clear_product_out_of_stock(
                    tg_user_id, product_id, marked_at=undo
                )
            await session.commit()
            return card

    async def product(self, product_id: int) -> Product:
        async with self.sessions() as session:
            row = await session.get(Product, product_id)
            assert row is not None
            return row

    async def alert(self, alert_id: int) -> Alert:
        async with self.sessions() as session:
            row = await session.get(Alert, alert_id)
            assert row is not None
            return row

    async def apply(
        self, product_id: int, result: MarketplaceFetchResult
    ) -> FetchFailureReason | None:
        async with self.sessions() as session:
            outcome = await self.prices.apply_result(product_id, result, session)
            await session.commit()
            return outcome

    def refresher(self, *, deadline_seconds: float = 10.0) -> PriceRefresher:
        return PriceRefresher(
            self.prices,
            self.sessions,
            ProductRepository,
            UserRepository,
            concurrency=1,
            limiter=RefreshLimiter(60.0, lambda: 0.0),
            deadline_seconds=deadline_seconds,
        )


@pytest_asyncio.fixture
async def run(
    database_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Run]:
    clock = _Clock()
    for module in (tracking_module, price_module, notification_module):
        monkeypatch.setattr(module, "datetime", clock)
    bot = MagicMock(spec=Bot)
    notification = NotificationService(
        bot, alert_keyboard=lambda _product_id: InlineKeyboardMarkup(inline_keyboard=[])
    )
    client = MagicMock(spec=BaseMarketplaceClient)
    client.batch_size = 100

    def deny_network(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected HTTP request to {request.url.host}")

    engine = create_sqlite_engine(database_path)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(deny_network)
        ) as http:
            service = PriceService(
                notification,
                ProductRepository,
                AlertRepository,
                UserRepository,
                lambda _market, _http: client,
                http,
                3600,
            )
            yield _Run(sessions, http, clock, client, bot, service)
    finally:
        await engine.dispose()


async def _seed(
    run: _Run,
    session: AsyncSession,
    *,
    tg_user: int = _OWNER,
    marketplace: Marketplace = Marketplace.wb,
    article: int = _ARTICLE,
    size: int = 0,
) -> tuple[int, int]:
    user = await UserRepository(session).get_by_tg_id(tg_user)
    if user is None:
        user = await make_user(session, tg_user_id=tg_user)
    product = Product(
        user_id=user.id,
        marketplace=marketplace,
        article=article,
        wb_size_id=size,
        wb_size_name=str(size) if size else None,
        product_name="Stored item",
        current_price=10_000,
        previous_price=10_500,
        initial_price=12_000,
        price_fetched_at=_INITIAL,
        last_checked_at=_INITIAL,
        last_failure=ProductFailure.blocked,
        updated_at=run.clock.value,
    )
    session.add(product)
    await session.flush()
    alert = await make_alert(
        session, user_id=user.id, product_id=product.id, target_price=9_000
    )
    return product.id, alert.id


def _price_history(product: Product) -> tuple[object, ...]:
    return (
        product.current_price,
        product.previous_price,
        product.initial_price,
        product.price_fetched_at,
        product.last_checked_at,
        product.last_failure,
    )


async def test_mark_and_undo_are_scoped_and_a_stale_undo_cannot_clear_new_mark(
    run: _Run,
) -> None:
    async with run.sessions() as session, session.begin():
        target, alert_id = await _seed(run, session, size=7)
        sibling, _ = await _seed(run, session, size=8)
        different, _ = await _seed(run, session, article=456)
        foreign, _ = await _seed(run, session, tg_user=_OTHER, size=7)
        deleted, _ = await _seed(run, session, article=789)
        await session.execute(delete(Product).where(Product.id == deleted))

    run.clock.value = _FIRST_MARK
    card = await run.change(_OWNER, target)
    assert card is not None and card.product.id == target
    assert card.product.manual_out_of_stock_at == _FIRST_MARK

    run.clock.value = _FIRST_START
    repeated = await run.change(_OWNER, target)
    assert (
        repeated is not None and repeated.product.manual_out_of_stock_at == _FIRST_MARK
    )
    for tg_user, product_id in ((_OTHER, target), (_OWNER, deleted), (300, target)):
        assert await run.change(tg_user, product_id) is None
        assert await run.change(tg_user, product_id, undo=_FIRST_MARK) is None
    cleared = await run.change(_OWNER, target, undo=_FIRST_MARK)
    assert cleared is not None and cleared.product.manual_out_of_stock_at is None
    repeated_undo = await run.change(_OWNER, target, undo=_FIRST_MARK)
    assert (
        repeated_undo is not None
        and repeated_undo.product.manual_out_of_stock_at is None
    )
    assert (await run.product(target)).manual_out_of_stock_at is None

    run.clock.value = _MARK
    await run.change(_OWNER, target)
    stale = await run.change(_OWNER, target, undo=_FIRST_MARK)
    assert stale is not None and stale.product.manual_out_of_stock_at == _MARK
    target_row = await run.product(target)
    assert target_row.manual_out_of_stock_at == _MARK
    assert _price_history(target_row) == (
        10_000,
        10_500,
        12_000,
        _INITIAL,
        _INITIAL,
        ProductFailure.blocked,
    )
    assert target_row.updated_at == _INITIAL
    for product_id in (sibling, foreign, different):
        assert (await run.product(product_id)).manual_out_of_stock_at is None
    alert = await run.alert(alert_id)
    assert (
        alert.target_price,
        alert.direction,
        alert.is_active,
        alert.triggered_at,
    ) == (9_000, AlertDirection.below, True, None)
    async with run.sessions() as session:
        assert set(await session.scalars(select(User.tg_user_id))) == {_OWNER, _OTHER}
        assert set(await session.scalars(select(Product.id))) == {
            target,
            sibling,
            different,
            foreign,
        }
    run.client.get_products_data.assert_not_awaited()
    run.client.get_product_data.assert_not_awaited()
    run.bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("remark", [False, True], ids=["first-mark", "replacement"])
async def test_inflight_price_preserves_new_mark_and_next_request_clears_it(
    run: _Run, remark: bool
) -> None:
    async with run.sessions() as session, session.begin():
        product_id, alert_id = await _seed(run, session)
    if remark:
        run.clock.value = _FIRST_MARK
        await run.change(_OWNER, product_id)

    entered, finish = asyncio.Event(), asyncio.Event()

    async def marketplace_call(
        articles: list[int],
    ) -> dict[int, MarketplaceFetchResult]:
        assert articles == [_ARTICLE]
        entered.set()
        await finish.wait()
        return {_ARTICLE: MarketplaceProductData(name="Item", price=9_000)}

    async def refresh() -> None:
        result = await run.refresher().refresh_product(_OWNER, product_id)
        assert result == RefreshReport(1, 1, {})

    run.client.get_products_data.side_effect = marketplace_call
    run.clock.value = _FIRST_START
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(refresh())
        await entered.wait()
        if remark:
            cleared = await run.change(_OWNER, product_id, undo=_FIRST_MARK)
            assert (
                cleared is not None and cleared.product.manual_out_of_stock_at is None
            )
        run.clock.value = _MARK
        marked = await run.change(_OWNER, product_id)
        assert marked is not None and marked.product.manual_out_of_stock_at == _MARK
        assert (await run.product(product_id)).manual_out_of_stock_at == _MARK
        run.clock.value = _FIRST_RECEIPT
        finish.set()

    first = await run.product(product_id)
    assert first.manual_out_of_stock_at == _MARK
    assert _price_history(first) == (
        9_000,
        10_000,
        12_000,
        _FIRST_RECEIPT,
        _FIRST_RECEIPT,
        None,
    )
    run.bot.send_message.assert_awaited_once()
    assert run.bot.send_message.await_args.kwargs["chat_id"] == _OWNER
    assert (await run.alert(alert_id)).triggered_at == _FIRST_RECEIPT

    run.clock.value = _SECOND_START
    second_result = await run.refresher().refresh_product(_OWNER, product_id)
    assert second_result == RefreshReport(1, 1, {})
    assert run.client.get_products_data.await_args_list == [call([_ARTICLE])] * 2
    second = await run.product(product_id)
    assert second.manual_out_of_stock_at is None
    assert _price_history(second) == (
        9_000,
        9_000,
        12_000,
        _SECOND_START,
        _SECOND_START,
        None,
    )
    run.bot.send_message.assert_awaited_once()
    assert (await run.alert(alert_id)).triggered_at == _FIRST_RECEIPT
    already_cleared = await run.change(_OWNER, product_id, undo=_MARK)
    assert (
        already_cleared is not None
        and already_cleared.product.manual_out_of_stock_at is None
    )
    assert (await run.product(product_id)).manual_out_of_stock_at is None


@pytest.mark.parametrize(
    ("failure", "saved_failure", "reported"),
    [
        (FetchFailureReason.blocked, ProductFailure.blocked, RefreshFailure.blocked),
        (
            FetchFailureReason.not_found,
            ProductFailure.not_found,
            RefreshFailure.not_found,
        ),
        (
            FetchFailureReason.transport_error,
            ProductFailure.transport_error,
            RefreshFailure.transport_error,
        ),
        (
            FetchFailureReason.bad_payload,
            ProductFailure.bad_payload,
            RefreshFailure.bad_payload,
        ),
        (
            FetchFailureReason.out_of_stock,
            ProductFailure.out_of_stock,
            RefreshFailure.out_of_stock,
        ),
    ],
)
async def test_manual_list_refresh_reports_real_failure_without_clearing_mark(
    run: _Run,
    failure: FetchFailureReason,
    saved_failure: ProductFailure,
    reported: RefreshFailure,
) -> None:
    async with run.sessions() as session, session.begin():
        product_id, alert_id = await _seed(run, session, marketplace=Marketplace.ozon)
    run.clock.value = _MARK
    await run.change(_OWNER, product_id)
    run.client.get_products_data.return_value = {
        _ARTICLE: MarketplaceFetchFailure(reason=failure)
    }

    run.clock.value = _SECOND_START
    assert await run.refresher().refresh_list(_OWNER) == RefreshReport(
        1, 0, {reported: 1}
    )
    run.client.get_products_data.assert_awaited_once_with([_ARTICLE])
    product = await run.product(product_id)
    assert product.manual_out_of_stock_at == _MARK
    assert _price_history(product) == (
        10_000,
        10_500,
        12_000,
        _INITIAL,
        _SECOND_START,
        saved_failure,
    )
    run.bot.send_message.assert_not_awaited()
    assert (await run.alert(alert_id)).triggered_at is None


@pytest.mark.parametrize("expire", [False, True], ids=["exception", "deadline"])
async def test_manual_refresh_without_result_keeps_mark_and_previous_outcome(
    run: _Run, expire: bool
) -> None:
    async with run.sessions() as session, session.begin():
        product_id, alert_id = await _seed(run, session)
    run.clock.value = _MARK
    await run.change(_OWNER, product_id)
    run.clock.value = _SECOND_START
    if expire:

        async def pending(_articles: list[int]) -> dict[int, MarketplaceFetchResult]:
            await asyncio.Event().wait()
            return {}

        run.client.get_products_data.side_effect = pending
        refresher = run.refresher(deadline_seconds=0.0)
        reason = RefreshFailure.timed_out
    else:
        run.client.get_products_data.side_effect = RuntimeError("no response")
        refresher = run.refresher()
        reason = RefreshFailure.error
    assert await refresher.refresh_product(_OWNER, product_id) == RefreshReport(
        1, 0, {reason: 1}
    )
    run.client.get_products_data.assert_awaited_once_with([_ARTICLE])
    row = await run.product(product_id)
    assert row.manual_out_of_stock_at == _MARK
    assert _price_history(row) == (
        10_000,
        10_500,
        12_000,
        _INITIAL,
        _INITIAL,
        ProductFailure.blocked,
    )
    run.bot.send_message.assert_not_awaited()
    assert (await run.alert(alert_id)).triggered_at is None


async def test_scheduler_uses_exact_wb_size_and_same_price_can_clear_mark(
    run: _Run,
) -> None:
    async with run.sessions() as session, session.begin():
        minimum, _ = await _seed(run, session)
        exact, exact_alert = await _seed(run, session, size=7)
        missing, missing_alert = await _seed(run, session, size=8)
        alert = await session.get(Alert, exact_alert)
        assert alert is not None
        alert.target_price = 10_000
        alert.triggered_at = _FIRST_RECEIPT
    run.clock.value = _MARK
    for product_id in (minimum, exact, missing):
        await run.change(_OWNER, product_id)
    run.client.get_products_data.return_value = {
        _ARTICLE: MarketplaceProductData(
            name="Item",
            price=9_700,
            wb_sizes={7: WbSizeData(name="Exact size", price=10_000)},
        )
    }

    run.clock.value = _AFTER_COOLDOWN
    await run_price_check_pass(
        run.prices, run.sessions, concurrency=1, stop_event=asyncio.Event()
    )
    run.client.get_products_data.assert_awaited_once_with([_ARTICLE])
    unchanged_amount = await run.product(exact)
    assert unchanged_amount.manual_out_of_stock_at is None
    assert unchanged_amount.wb_size_name == "Exact size"
    assert _price_history(unchanged_amount) == (
        10_000,
        10_000,
        12_000,
        _AFTER_COOLDOWN,
        _AFTER_COOLDOWN,
        None,
    )
    minimum_row = await run.product(minimum)
    assert (minimum_row.manual_out_of_stock_at, minimum_row.current_price) == (
        None,
        9_700,
    )
    missing_row = await run.product(missing)
    assert missing_row.manual_out_of_stock_at == _MARK
    assert _price_history(missing_row) == (
        10_000,
        10_500,
        12_000,
        _INITIAL,
        _AFTER_COOLDOWN,
        ProductFailure.out_of_stock,
    )
    run.bot.send_message.assert_awaited_once()
    assert "Размер: Exact size" in run.bot.send_message.await_args.kwargs["text"]
    assert (await run.alert(exact_alert)).triggered_at == _AFTER_COOLDOWN
    assert (await run.alert(missing_alert)).triggered_at is None


async def test_delayed_raw_failure_does_not_change_price_status_or_mark(
    run: _Run,
) -> None:
    async with run.sessions() as session, session.begin():
        product_id, _ = await _seed(run, session)
    run.clock.value = _FIRST_START
    run.client.get_products_data.return_value = {
        _ARTICLE: MarketplaceFetchFailure(reason=FetchFailureReason.out_of_stock)
    }
    delayed = (await run.prices.fetch_prices(Marketplace.wb, [_ARTICLE]))[_ARTICLE]

    run.clock.value = _FIRST_RECEIPT
    run.client.get_products_data.return_value = {
        _ARTICLE: MarketplaceProductData(name="Item", price=11_000)
    }
    assert await run.refresher().refresh_product(_OWNER, product_id) == RefreshReport(
        1, 1, {}
    )
    run.clock.value = _SECOND_START
    await run.change(_OWNER, product_id)
    run.clock.value = _SECOND_RECEIPT
    assert await run.apply(product_id, delayed) is FetchFailureReason.out_of_stock
    row = await run.product(product_id)
    assert row.manual_out_of_stock_at == _SECOND_START
    assert _price_history(row) == (
        11_000,
        10_000,
        12_000,
        _FIRST_RECEIPT,
        _FIRST_RECEIPT,
        None,
    )
    run.bot.send_message.assert_not_awaited()


@pytest.fixture
def ozon_capture() -> bytes:
    return (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "ozon"
        / "entrypoint_3593896354.json"
    ).read_bytes()


async def test_ozon_refresh_rejects_foreign_sku_then_accepts_exact_offer(
    run: _Run, ozon_capture: bytes
) -> None:
    article = 3593896354
    foreign = json.loads(ozon_capture)
    foreign["widgetStates"]["webDetailSKU-3385551-default-1"] = (
        '{"copyText":"3593896355"}'
    )
    transport = FakeOzonSession(
        OzonReply(200, json.dumps(foreign, ensure_ascii=False).encode()),
        OzonReply(200, ozon_capture),
    )
    ozon = OzonClient(transport, StubOzonAccess())
    run.client.get_products_data.side_effect = ozon.get_products_data
    async with run.sessions() as session, session.begin():
        product_id, alert_id = await _seed(
            run, session, marketplace=Marketplace.ozon, article=article
        )
    run.clock.value = _MARK
    await run.change(_OWNER, product_id)

    run.clock.value = _SECOND_START
    assert await run.refresher().refresh_product(_OWNER, product_id) == RefreshReport(
        1, 0, {RefreshFailure.bad_payload: 1}
    )
    rejected = await run.product(product_id)
    assert rejected.manual_out_of_stock_at == _MARK
    assert _price_history(rejected) == (
        10_000,
        10_500,
        12_000,
        _INITIAL,
        _SECOND_START,
        ProductFailure.bad_payload,
    )

    run.clock.value = _SECOND_RECEIPT
    assert await run.refresher().refresh_product(_OWNER, product_id) == RefreshReport(
        1, 1, {}
    )
    accepted = await run.product(product_id)
    assert accepted.manual_out_of_stock_at is None
    assert _price_history(accepted) == (
        47_100,
        10_000,
        12_000,
        _SECOND_RECEIPT,
        _SECOND_RECEIPT,
        None,
    )
    assert len(transport.requests) == 2
    run.bot.send_message.assert_not_awaited()
    assert (await run.alert(alert_id)).triggered_at is None
