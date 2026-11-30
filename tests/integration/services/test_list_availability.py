"""Persisted stock and price transitions as seen on the list and card."""

from collections.abc import AsyncIterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import call
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.handlers.list_products as list_module
import app.handlers.product_card as card_module
import app.services.price_service as price_module
from app.bot.keyboards import ProductCardCb
from app.core.database import create_sqlite_engine
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.repositories.alert import AlertRepository
from app.repositories.product import ProductRepository
from app.repositories.user import UserRepository
from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.schemas.marketplace import MarketplaceProductData
from app.services.base_client import BaseMarketplaceClient
from app.services.notification import NotificationService
from app.services.price_service import PriceService
from app.services.tracking import TrackingService

_USER = 42
_ARTICLE = 123
_INITIAL = datetime(2026, 11, 29, 11, 15, tzinfo=UTC)
_OUTAGE = datetime(2026, 11, 29, 11, 40, tzinfo=UTC)
_RECOVERY = datetime(2026, 11, 29, 11, 50, tzinfo=UTC)
_SCREEN_TIME = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
_ZONE = ZoneInfo("UTC")
_DISCLAIMER = "Цена без учёта персональных скидок."


@pytest_asyncio.fixture
async def sessions(
    database_path: Path,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_sqlite_engine(database_path)
    try:
        yield async_sessionmaker(engine, autoflush=False, expire_on_commit=False)
    finally:
        await engine.dispose()


def _reject_http(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"Unexpected HTTP request: {request.method}")


@pytest.mark.asyncio
async def test_list_replaces_the_old_price_with_stock_status_then_shows_the_new_price(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    screen_clock = MagicMock(spec=datetime)
    screen_clock.now.return_value = _SCREEN_TIME
    monkeypatch.setattr(list_module, "datetime", screen_clock)
    monkeypatch.setattr(card_module, "datetime", screen_clock)
    price_clock = MagicMock(spec=datetime)
    monkeypatch.setattr(price_module, "datetime", price_clock)

    client = MagicMock(spec=BaseMarketplaceClient)
    client.get_products_data.side_effect = [
        {_ARTICLE: MarketplaceFetchFailure(reason=FetchFailureReason.out_of_stock)},
        {_ARTICLE: MarketplaceProductData(name="Куртка", price=145_000)},
    ]
    notification = AsyncMock(spec=NotificationService)

    def client_for(
        marketplace: Marketplace, _http: httpx.AsyncClient
    ) -> BaseMarketplaceClient:
        assert marketplace is Marketplace.wb
        return client

    async with httpx.AsyncClient(transport=httpx.MockTransport(_reject_http)) as http:
        prices = PriceService(
            notification,
            ProductRepository,
            AlertRepository,
            UserRepository,
            client_for,
            http,
            0,
        )

        def tracking(session: AsyncSession) -> TrackingService:
            return TrackingService(session, http, client_for, 50)

        async def check(
            product_id: int, received_at: datetime
        ) -> FetchFailureReason | None:
            price_clock.now.return_value = received_at
            results = await prices.fetch_prices(Marketplace.wb, [_ARTICLE])
            price_clock.now.return_value = received_at + timedelta(minutes=1)
            async with sessions() as session:
                reason = await prices.apply_result(
                    product_id, results[_ARTICLE], session
                )
                await session.commit()
                return reason

        async with sessions() as session:
            alert = await tracking(session).add_tracking(
                _USER,
                Marketplace.wb,
                _ARTICLE,
                "Куртка",
                120_000,
                100_000,
                price_fetched_at=_INITIAL,
            )
            product_id = alert.product_id
            await session.commit()

        async with sessions() as session:
            text, keyboard = await list_module._list_screen(
                tracking(session), _USER, _ZONE, 900
            )
            assert text == f"Вы следите за товарами: 1.\nЦены на 11:15\n{_DISCLAIMER}"
            button = keyboard.inline_keyboard[0][0]
            assert (button.text, button.callback_data) == (
                "🕓 · 1\u00a0200\u00a0₽ · Куртка",
                f"pcard:{product_id}",
            )

        assert await check(product_id, _OUTAGE) is FetchFailureReason.out_of_stock
        async with sessions() as session:
            service = tracking(session)
            text, keyboard = await list_module._list_screen(service, _USER, _ZONE, 900)
            button = keyboard.inline_keyboard[0][0]
            data = button.callback_data
            assert data == f"pcard:{product_id}"
            card = await service.get_product_card(
                _USER, ProductCardCb.unpack(data).product_id
            )
            assert card is not None
            assert card.product.last_failure is ProductFailure.out_of_stock
            assert card.product.current_price == 120_000
            assert card.product.price_fetched_at == _INITIAL
            card_text, _ = card_module.card_screen(card, _ZONE)
            assert (
                "\nПоследняя известная цена: 1\u00a0200\u00a0₽ (цена на 11:15)\n"
                "Сейчас нет в наличии.\n" in card_text
            )
            assert text == "Вы следите за товарами: 1."
            assert button.text == "Нет в наличии · Куртка"

        assert await check(product_id, _RECOVERY) is None
        async with sessions() as session:
            service = tracking(session)
            page = await service.list_page(_USER, 1)
            assert len(page.products) == 1
            saved = page.products[0]
            assert saved.id == product_id
            assert saved.last_failure is None
            assert saved.current_price == 145_000
            assert saved.price_fetched_at == _RECOVERY

            text, keyboard = await list_module._list_screen(service, _USER, _ZONE, 900)
            assert text == f"Вы следите за товарами: 1.\nЦены на 11:50\n{_DISCLAIMER}"
            button = keyboard.inline_keyboard[0][0]
            assert (button.text, button.callback_data) == (
                "1\u00a0450\u00a0₽ · Куртка",
                f"pcard:{product_id}",
            )

    assert client.get_products_data.await_args_list == [
        call([_ARTICLE]),
        call([_ARTICLE]),
    ]
    notification.send_alert.assert_not_awaited()
