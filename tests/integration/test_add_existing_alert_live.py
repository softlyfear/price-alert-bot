"""Exercise card confirmation through production middleware and SQLite."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery
from aiogram.methods import SendMessage
from sqlalchemy import Connection
from sqlalchemy import delete
from sqlalchemy import event
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import texts
from app.bot.keyboards import CB_ADD_CONFIRM
from app.bot.keyboards import AddDirectionCb
from app.bot.keyboards import AlertAddCb
from app.bot.keyboards import AlertRemoveCb
from app.bot.keyboards import ProductCardCb
from app.bot.keyboards import ProductRemoveCb
from app.bot.setup import create_dispatcher
from app.bot.states import AddProduct
from app.core.database import create_sqlite_engine
from app.models.alert import Alert
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.models.product import Product
from app.models.user import User
from app.services.base_client import BaseMarketplaceClient
from app.services.tracking import TrackingService
from tests.unit.conftest import build_fake_bot
from tests.unit.conftest import send_message_responder
from tests.unit.handlers.add_dialog_support import _USER
from tests.unit.handlers.add_dialog_support import _Dialog
from tests.unit.handlers.add_dialog_support import _Faults
from tests.unit.handlers.card_dialog_support import callbacks

_OWNER = 17
_OTHER = 18
_ORIGINAL = 41
_OLD_ALERT = 61
_ARTICLE = 12_345_678
_SIZE = 789
_STAMP = datetime(2024, 1, 2, 3, 4, tzinfo=UTC)
_MAIN = ["menu:add", "menu:list", "menu:help"]


@dataclass
class _Snapshot:
    users: list[tuple[object, ...]]
    products: list[tuple[object, ...]]
    alerts: list[tuple[object, ...]]


@dataclass
class _Rig:
    sessions: async_sessionmaker[AsyncSession]
    dialog: _Dialog
    sql: list[tuple[Connection, str]]

    async def snapshot(self) -> _Snapshot:
        async with self.sessions() as session:
            return _Snapshot(
                [
                    tuple(r)
                    for r in await session.execute(
                        select(User.__table__).order_by(User.id)
                    )
                ],
                [
                    tuple(r)
                    for r in await session.execute(
                        select(Product.__table__).order_by(Product.id)
                    )
                ],
                [
                    tuple(r)
                    for r in await session.execute(
                        select(Alert.__table__).order_by(Alert.id)
                    )
                ],
            )

    async def open(self, *, message_id: int = 5) -> None:
        await self.dialog.press(
            ProductCardCb(product_id=_ORIGINAL).pack(), message_id=message_id
        )
        add = AlertAddCb(product_id=_ORIGINAL).pack()
        assert add in callbacks(self.dialog.edits[-1])
        await self.dialog.press(add, message_id=message_id)
        assert await self.dialog.state() == AddProduct.waiting_target_price.state

    async def amount(self, amount: str = "1500") -> int:
        await self.dialog.say(amount)
        return await self.card_id()

    async def card_id(self) -> int:
        assert await self.dialog.state() == AddProduct.confirming.state
        card_id = (await self.dialog.data())["confirm_message_id"]
        assert type(card_id) is int
        return card_id

    async def confirm(self, message_id: int) -> list[tuple[Connection, str]]:
        start = len(self.sql)
        await self.dialog.press(CB_ADD_CONFIRM, message_id=message_id)
        return self.sql[start:]


def _product(
    *,
    product_id: int | None = None,
    user_id: int = _OWNER,
    article: int = _ARTICLE,
    price: int = 200_000,
) -> Product:
    return Product(
        id=product_id,
        user_id=user_id,
        marketplace=Marketplace.wb,
        article=article,
        wb_size_id=_SIZE,
        wb_size_name="42",
        product_name="Кеды",
        current_price=price,
        previous_price=210_000,
        initial_price=220_000,
        last_failure=ProductFailure.blocked,
        last_checked_at=_STAMP,
        price_fetched_at=_STAMP,
        created_at=_STAMP,
        updated_at=_STAMP,
    )


def _alert(
    alert_id: int,
    product_id: int,
    *,
    active: bool = True,
    target: int = 140_000,
    direction: AlertDirection = AlertDirection.below,
) -> Alert:
    return Alert(
        id=alert_id,
        user_id=_OWNER,
        product_id=product_id,
        target_price=target,
        direction=direction,
        is_active=active,
        triggered_at=_STAMP,
        created_at=_STAMP,
        updated_at=_STAMP,
    )


@pytest_asyncio.fixture
async def live(database_path: Path) -> AsyncIterator[_Rig]:
    engine = create_sqlite_engine(database_path)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    sql: list[tuple[Connection, str]] = []
    network: list[object] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        sql.append((conn, statement.strip().upper()))

    @event.listens_for(engine.sync_engine, "commit")
    def commit(conn: Connection) -> None:
        sql.append((conn, "COMMIT"))

    def no_http(request: httpx.Request) -> httpx.Response:
        network.append(request)
        pytest.fail("Card confirmation must not contact a marketplace")

    def no_client(
        marketplace: Marketplace, client: httpx.AsyncClient
    ) -> BaseMarketplaceClient:
        network.append(marketplace)
        pytest.fail("Card confirmation must not even construct a marketplace client")

    bot = build_fake_bot(responder=send_message_responder())
    storage = MemoryStorage()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(no_http)) as http:
            dispatcher = create_dispatcher(storage, sessions, http, 2, no_client)
            dispatcher["display_timezone"] = ZoneInfo("Europe/Moscow")
            dispatcher["scheduler_interval_seconds"] = 900
            yield _Rig(sessions, _Dialog(dispatcher, bot, _Faults()), sql)
            assert network == []
    finally:
        await storage.close()
        await bot.session.close()
        await engine.dispose()


async def _seed(
    live: _Rig,
    *,
    owner: int = _OWNER,
    price: int = 200_000,
    personal_limit: int | None = None,
    prior_active: bool | None = True,
    others: int = 0,
    prior_target: int = 140_000,
    prior_direction: AlertDirection = AlertDirection.below,
) -> None:
    async with live.sessions.begin() as session:
        session.add_all(
            [
                User(id=_OWNER, tg_user_id=_USER, product_limit=personal_limit),
                User(id=_OTHER, tg_user_id=88),
            ]
        )
        await session.flush()
        session.add(_product(product_id=_ORIGINAL, user_id=owner, price=price))
        for i in range(others):
            session.add(
                _product(product_id=_ORIGINAL + 1 + i, article=_ARTICLE + 1 + i)
            )
        await session.flush()
        if prior_active is not None:
            assert owner == _OWNER
            session.add(
                _alert(
                    _OLD_ALERT,
                    _ORIGINAL,
                    active=prior_active,
                    target=prior_target,
                    direction=prior_direction,
                )
            )
        for i in range(others):
            session.add(_alert(_OLD_ALERT + 1 + i, _ORIGINAL + 1 + i))


def _assert_writer(trace: list[tuple[Connection, str]], *, insert: bool) -> None:
    assert trace[0][1] == "BEGIN IMMEDIATE"
    assert trace[1][1].startswith("SELECT") and "FROM USERS" in trace[1][1]
    assert trace[-1][1] == "COMMIT"
    assert all(conn is trace[0][0] for conn, _ in trace)
    writes = [sql for _, sql in trace if sql.startswith(("INSERT", "UPDATE", "DELETE"))]
    if insert:
        assert len(writes) == 1 and writes[0].startswith("INSERT INTO ALERTS")
    else:
        assert writes == []


async def _assert_only_new_alert(
    live: _Rig,
    before: _Snapshot,
    *,
    direction: AlertDirection,
    product_id: int = _ORIGINAL,
) -> None:
    after = await live.snapshot()
    assert after.users == before.users
    assert after.products == before.products
    assert after.alerts[:-1] == before.alerts
    async with live.sessions() as session:
        added = await session.scalar(select(Alert).order_by(Alert.id.desc()).limit(1))
    assert len(after.alerts) == len(before.alerts) + 1
    assert added is not None
    assert (added.user_id, added.product_id, added.direction, added.target_price) == (
        _OWNER,
        product_id,
        direction,
        150_000,
    )
    assert added.is_active is True
    assert added.triggered_at is None


async def _assert_finished(live: _Rig, base: int, text: str) -> None:
    answer, shown = live.dialog.requests[base:]
    assert isinstance(shown, SendMessage)
    assert shown.text == text
    assert callbacks(shown) == _MAIN
    assert isinstance(answer, AnswerCallbackQuery)
    assert (answer.text, answer.show_alert) == (None, None)
    assert await live.dialog.state() is None
    assert await live.dialog.data() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("removal", ["product", "last-alert", "replacement"])
async def test_deleted_card_never_recreates_product_or_writes_to_same_identity(
    live: _Rig,
    removal: str,
) -> None:
    await _seed(live)
    await live.open()
    card_id = await live.amount()

    await live.dialog.press(ProductCardCb(product_id=_ORIGINAL).pack(), message_id=9)
    remove = (
        AlertRemoveCb(alert_id=_OLD_ALERT, product_id=_ORIGINAL).pack()
        if removal == "last-alert"
        else ProductRemoveCb(product_id=_ORIGINAL).pack()
    )
    assert remove in callbacks(live.dialog.edits[-1])
    await live.dialog.press(remove, message_id=9)
    after_removal = await live.snapshot()
    assert after_removal.products == after_removal.alerts == []
    if removal == "replacement":
        async with live.sessions.begin() as session:
            replacement = _product(price=110_000)
            replacement.product_name = "Новая строка"
            session.add(replacement)
        assert replacement.id != _ORIGINAL
    before = await live.snapshot()

    base = len(live.dialog.requests)
    trace = await live.confirm(card_id)

    assert await live.snapshot() == before
    _assert_writer(trace, insert=False)
    await _assert_finished(live, base, "Товар уже не отслеживается")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "updated", "confirmed"),
    [
        (200_000, 100_000, AlertDirection.below),
        (100_000, 200_000, AlertDirection.above),
        (0, 200_000, AlertDirection.above),
    ],
    ids=["stale-known-below", "stale-known-above", "explicit-then-price-appears"],
)
async def test_card_keeps_confirmed_direction_and_writes_only_one_alert(
    live: _Rig,
    initial: int,
    updated: int,
    confirmed: AlertDirection,
) -> None:
    await _seed(live, price=initial, personal_limit=1)
    await live.open()
    if initial == 0:
        await live.dialog.say("1500")
        assert await live.dialog.state() == AddProduct.waiting_direction.state
        direction_button = AddDirectionCb(direction=AlertDirection.above).pack()
        assert direction_button in callbacks(live.dialog.sent[-1])
        await live.dialog.press(direction_button, message_id=1000)
        card_id = await live.card_id()
    else:
        card_id = await live.amount()
    shown_direction = "ниже" if confirmed is AlertDirection.below else "выше"
    assert shown_direction in live.dialog.sent[-1].text
    async with live.sessions.begin() as session:
        await session.execute(
            update(Product)
            .where(Product.id == _ORIGINAL)
            .values(
                current_price=updated, product_name="Обновлённое имя", last_failure=None
            )
        )
    before = await live.snapshot()

    base = len(live.dialog.requests)
    trace = await live.confirm(card_id)

    _assert_writer(trace, insert=True)
    await _assert_only_new_alert(live, before, direction=confirmed)
    assert [type(method) for method in live.dialog.requests[base:]] == [
        AnswerCallbackQuery,
        SendMessage,
    ]
    assert live.dialog.sent[-1].text.startswith("Отслеживание добавлено:")
    assert shown_direction in live.dialog.sent[-1].text
    assert await live.dialog.state() is None
    assert await live.dialog.data() == {}


def _old_draft(*, link: bool) -> dict[str, object]:
    draft: dict[str, object] = {
        "marketplace": "wb",
        "article": _ARTICLE,
        "product_name": "Кеды",
        "current_price": 200_000,
        "wb_size_id": _SIZE,
        "wb_size_name": "42",
        "price_fetched_at": _STAMP.isoformat(),
        "target_price": 150_000,
        "price_unknown": False,
        "direction": None,
        "confirm_message_id": 1000,
    }
    if link:
        draft["link_message_id"] = 77
    return draft


@pytest.mark.asyncio
@pytest.mark.parametrize("victim", ["foreign", "unknown-user"])
async def test_bound_confirmation_never_creates_a_user_or_targets_foreign_product(
    live: _Rig,
    victim: str,
) -> None:
    await _seed(live, owner=_OTHER, prior_active=None)
    if victim == "unknown-user":
        async with live.sessions.begin() as session:
            await session.execute(delete(User).where(User.id == _OWNER))
    before = await live.snapshot()
    await live.dialog.set_state(
        AddProduct.confirming.state, {**_old_draft(link=False), "product_id": _ORIGINAL}
    )

    trace = await live.confirm(1000)

    _assert_writer(trace, insert=False)
    assert await live.snapshot() == before
    await _assert_finished(live, 0, "Товар уже не отслеживается")


@pytest.mark.asyncio
@pytest.mark.parametrize("matching_product", [False, True])
@pytest.mark.parametrize("link_marker", [False, True])
async def test_old_snapshot_requires_link_provenance_even_if_identity_matches(
    live: _Rig,
    matching_product: bool,
    link_marker: bool,
) -> None:
    if matching_product:
        await _seed(live)
    before = await live.snapshot()
    await live.dialog.set_state(
        AddProduct.confirming.state, _old_draft(link=link_marker)
    )

    trace = await live.confirm(1000)

    if not link_marker:
        assert trace == []
        assert await live.snapshot() == before
        await _assert_finished(live, 0, texts.ADD_STALE_TEXT)
        return
    assert live.dialog.sent[-1].text.startswith("Отслеживание добавлено:")
    assert await live.dialog.state() is None
    async with live.sessions() as session:
        product = (await session.scalars(select(Product))).one()
        owner = (
            await session.scalars(select(User).where(User.id == product.user_id))
        ).one()
        alerts = (await session.scalars(select(Alert).order_by(Alert.id))).all()
        assert owner.tg_user_id == _USER
        assert (product.marketplace, product.article, product.wb_size_id) == (
            Marketplace.wb,
            _ARTICLE,
            _SIZE,
        )
        if matching_product:
            assert product.id == _ORIGINAL
        assert len(alerts) == (2 if matching_product else 1)
        assert (
            alerts[-1].user_id,
            alerts[-1].product_id,
            alerts[-1].target_price,
            alerts[-1].direction,
        ) == (owner.id, product.id, 150_000, AlertDirection.below)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_active", "other_active", "personal_limit", "refused_limit"),
    [
        (True, 2, 1, None),
        (False, 1, 1, 1),
        (False, 2, None, 2),
        (False, 2, 3, None),
        (False, 1, None, None),
    ],
    ids=[
        "counted-above-reduced-limit",
        "personal-limit-wins",
        "global-limit",
        "higher-personal-limit-wins",
        "global-free-slot",
    ],
)
async def test_card_confirmation_counts_only_active_products_for_effective_limit(
    live: _Rig,
    existing_active: bool,
    other_active: int,
    personal_limit: int | None,
    refused_limit: int | None,
) -> None:
    await _seed(
        live,
        prior_active=existing_active,
        personal_limit=personal_limit,
        others=other_active,
    )
    await live.open()
    card_id = await live.amount()
    before = await live.snapshot()
    base = len(live.dialog.requests)

    trace = await live.confirm(card_id)

    if refused_limit is not None:
        _assert_writer(trace, insert=False)
        assert await live.snapshot() == before
        await _assert_finished(
            live,
            base,
            f"Достигнут лимит товаров: {refused_limit}. "
            "Чтобы добавить новый, сначала перестаньте следить за одним из текущих.",
        )
    else:
        _assert_writer(trace, insert=True)
        await _assert_only_new_alert(live, before, direction=AlertDirection.below)
        assert live.dialog.sent[-1].text.startswith("Отслеживание добавлено:")


@pytest.mark.asyncio
async def test_limit_refusal_precedes_duplicate_for_inactive_product(
    live: _Rig,
) -> None:
    await _seed(live, prior_active=False, prior_target=150_000, others=2)
    await live.open()
    card_id = await live.amount()
    before = await live.snapshot()
    base = len(live.dialog.requests)

    trace = await live.confirm(card_id)

    _assert_writer(trace, insert=False)
    assert await live.snapshot() == before
    await _assert_finished(live, base, texts.limit_exceeded_text(2))


@pytest.mark.asyncio
@pytest.mark.parametrize("same_direction", [True, False], ids=["duplicate", "opposite"])
async def test_card_duplicate_requires_both_amount_and_direction(
    live: _Rig,
    same_direction: bool,
) -> None:
    await _seed(
        live,
        personal_limit=1,
        prior_target=150_000,
        prior_direction=(
            AlertDirection.below if same_direction else AlertDirection.above
        ),
    )
    await live.open()
    card_id = await live.amount()
    before = await live.snapshot()

    await live.confirm(card_id)

    if not same_direction:
        await _assert_only_new_alert(live, before, direction=AlertDirection.below)
        return
    assert await live.snapshot() == before
    assert live.dialog.edits[-1].text == texts.ALERT_DUPLICATE_TEXT
    assert live.dialog.edits[-1].message_id == card_id
    assert await live.dialog.state() == AddProduct.waiting_target_price.state
    assert (await live.dialog.data())["product_id"] == _ORIGINAL

    card_id = await live.amount("1200")
    await live.confirm(card_id)

    after = await live.snapshot()
    assert after.users == before.users
    assert after.products == before.products
    assert after.alerts[:-1] == before.alerts
    async with live.sessions() as session:
        added = (
            await session.scalars(select(Alert).where(Alert.target_price == 120_000))
        ).one()
        assert (added.user_id, added.product_id, added.direction) == (
            _OWNER,
            _ORIGINAL,
            AlertDirection.below,
        )
    assert await live.dialog.state() is None


@pytest.mark.asyncio
async def test_existing_alert_insert_is_rolled_back_by_its_caller(live: _Rig) -> None:
    await _seed(live)
    before = await live.snapshot()
    workflow = live.dialog.dispatcher.workflow_data
    async with live.sessions() as session:
        service = TrackingService(
            session, workflow["http_client"], workflow["client_factory"], 2
        )

        alert = await service.add_alert_to_existing_product(
            _USER, _ORIGINAL, 150_000, direction=AlertDirection.below
        )

        assert alert is not None
        assert (
            await session.scalar(select(Alert.id).where(Alert.id == alert.id))
            == alert.id
        )
        assert await live.snapshot() == before
        await session.rollback()
    assert await live.snapshot() == before
