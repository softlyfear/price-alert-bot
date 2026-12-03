"""Dispatcher regressions for personal availability callbacks and rendering."""

from datetime import UTC
from datetime import datetime
from typing import cast
from unittest.mock import MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery

from app.bot import texts
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.services.tracking import ProductCard
from tests.unit.handlers.add_dialog_support import _USER
from tests.unit.handlers.add_dialog_support import _Dialog
from tests.unit.handlers.card_dialog_support import ADD_DATA
from tests.unit.handlers.card_dialog_support import ADD_STATES
from tests.unit.handlers.card_dialog_support import NB
from tests.unit.handlers.card_dialog_support import card
from tests.unit.handlers.card_dialog_support import page_of
from tests.unit.handlers.card_dialog_support import product
from tests.unit.handlers.card_dialog_support import rows

pytestmark = pytest.mark.asyncio

_MARK = datetime(2026, 10, 21, 12, 0, 0, 123456, tzinfo=UTC)
_MARK_DATA = "pmark:5"
_UNDO_DATA = "punmark:5:63928180800123456"
_STATUS = "Нет в наличии"


def _marked(marketplace: Marketplace = Marketplace.wb) -> ProductCard:
    result = card(list_page=2)
    result.product.marketplace = marketplace
    result.product.manual_out_of_stock_at = _MARK
    result.product.last_checked_at = _MARK
    result.product.created_at = datetime(2026, 10, 19, 9, tzinfo=UTC)
    result.product.initial_price = 200_000
    result.product.last_failure = (
        ProductFailure.blocked
        if marketplace is Marketplace.ozon
        else ProductFailure.out_of_stock
    )
    return result


def _answers(dialog: _Dialog) -> list[tuple[str | None, bool | None]]:
    return [(answer.text, answer.show_alert) for answer in dialog.callback_answers]


@pytest.mark.parametrize("marketplace", [Marketplace.wb, Marketplace.ozon])
async def test_mark_then_undo_edits_same_card_without_spending_refresh_or_fsm(
    card_dialog: _Dialog, card_service: MagicMock, marketplace: Marketplace
) -> None:
    marked = _marked(marketplace)
    unmarked = _marked(marketplace)
    unmarked.product.manual_out_of_stock_at = None
    card_service.get_product_card.return_value = unmarked
    card_service.mark_product_out_of_stock.return_value = marked
    card_service.clear_product_out_of_stock.return_value = unmarked
    await card_dialog.set_state(ADD_STATES[0], ADD_DATA)

    await card_dialog.press("pcard:5")
    assert rows(card_dialog.edits[0])[1] == [("Отметить: нет в наличии", _MARK_DATA)]
    await card_dialog.press(_MARK_DATA)
    card_service.mark_product_out_of_stock.assert_awaited_once_with(_USER, 5)
    text = card_dialog.edits[1].text
    assert text is not None
    assert f"Последняя известная цена: 1{NB}755{NB}₽ (цена на 14:05)" in text
    assert _STATUS in text.splitlines()
    assert "Сейчас нет в наличии." not in text
    assert f"При добавлении: 2{NB}000{NB}₽ (19.10)" in text
    assert f"Пороги:\n📉 1{NB}500{NB}₽" in text
    assert rows(card_dialog.edits[1])[1] == [("Снять отметку", _UNDO_DATA)]
    assert rows(card_dialog.edits[1])[-1] == [
        ("← К списку", "lpage:2"),
        ("Главное меню", "menu:start"),
    ]

    await card_dialog.press(_UNDO_DATA)
    card_service.clear_product_out_of_stock.assert_awaited_once_with(
        _USER, 5, marked_at=_MARK
    )
    after = card_dialog.edits[2].text
    assert after is not None and _STATUS not in after
    assert ("Сейчас нет в наличии." in after) is (marketplace is Marketplace.wb)
    assert rows(card_dialog.edits[2]) == rows(card_dialog.edits[0])
    assert len({edit.message_id for edit in card_dialog.edits}) == 1
    assert card_dialog.sent == []
    assert _answers(card_dialog) == [(None, None)] * 3
    assert await card_dialog.state() == ADD_STATES[0]
    assert await card_dialog.data() == ADD_DATA
    refresher = cast(MagicMock, card_dialog.dispatcher["price_refresher"])
    refresher.reserve.assert_not_called()
    refresher.refresh_product.assert_not_awaited()
    refresher.refresh_list.assert_not_awaited()
    card_service.preview.assert_not_awaited()


@pytest.mark.parametrize("delivery", ["inaccessible", "edit-refused"])
async def test_mark_fallback_sends_current_card_and_answers_once(
    card_dialog: _Dialog, card_service: MagicMock, delivery: str
) -> None:
    card_service.mark_product_out_of_stock.return_value = _marked()
    if delivery == "edit-refused":
        card_dialog.faults.edit_error = TelegramBadRequest(
            method=MagicMock(), message="message can't be edited"
        )

    await card_dialog.press(_MARK_DATA, accessible=delivery != "inaccessible")

    assert len(card_dialog.sent) == 1
    assert _STATUS in card_dialog.sent[0].text.splitlines()
    assert rows(card_dialog.sent[0])[1] == [("Снять отметку", _UNDO_DATA)]
    assert _answers(card_dialog) == [(None, None)]
    card_service.mark_product_out_of_stock.assert_awaited_once_with(_USER, 5)


@pytest.mark.parametrize(
    ("data", "with_message"),
    [
        (_MARK_DATA, False),
        (_UNDO_DATA, False),
        ("pmark:05", True),
        ("pmark:2147483648", True),
        ("pmark:0", True),
        ("pmark", True),
        ("punmark:5:-1", True),
        ("punmark:5:1.0", True),
        ("punmark:5:315537897600000000", True),
        ("punmark:5", True),
        ("punmark:5:1:2", True),
    ],
)
async def test_bad_stock_callback_answers_stale_once_without_mutation(
    card_dialog: _Dialog, card_service: MagicMock, data: str, with_message: bool
) -> None:
    await card_dialog.press(data, with_message=with_message)

    assert [type(request) for request in card_dialog.requests] == [AnswerCallbackQuery]
    assert _answers(card_dialog) == [(texts.LIST_STALE_BUTTON_ALERT_TEXT, True)]
    card_service.mark_product_out_of_stock.assert_not_awaited()
    card_service.clear_product_out_of_stock.assert_not_awaited()


@pytest.mark.parametrize("data", [_MARK_DATA, _UNDO_DATA])
async def test_foreign_or_missing_stock_target_only_gets_gone_popup(
    card_dialog: _Dialog, card_service: MagicMock, data: str
) -> None:
    card_service.mark_product_out_of_stock.return_value = None
    card_service.clear_product_out_of_stock.return_value = None

    await card_dialog.press(data)

    assert [type(request) for request in card_dialog.requests] == [AnswerCallbackQuery]
    assert _answers(card_dialog) == [(texts.LIST_GONE_ALERT_TEXT, True)]


async def test_stale_undo_redraws_the_still_active_new_mark(
    card_dialog: _Dialog, card_service: MagicMock
) -> None:
    card_service.clear_product_out_of_stock.return_value = _marked()

    await card_dialog.press("punmark:5:63928180800123455")

    card_service.clear_product_out_of_stock.assert_awaited_once_with(
        _USER, 5, marked_at=_MARK.replace(microsecond=123455)
    )
    assert rows(card_dialog.outcome)[1] == [("Снять отметку", _UNDO_DATA)]
    assert _STATUS in (card_dialog.outcome.text or "").splitlines()
    assert _answers(card_dialog) == [(None, None)]


@pytest.mark.parametrize(
    "hidden_stamp",
    [None, datetime(2026, 10, 21, 11, 55, tzinfo=UTC)],
    ids=["hidden-unknown", "hidden-newer"],
)
async def test_mixed_list_uses_only_visible_price_to_date_list(
    card_dialog: _Dialog, card_service: MagicMock, hidden_stamp: datetime | None
) -> None:
    hidden = _marked(Marketplace.ozon).product
    hidden.product_name = "Скрытый Ozon"
    hidden.price_fetched_at = hidden_stamp
    visible = product(6)
    visible.product_name = "Видимый WB"
    card_service.list_page.return_value = page_of([hidden, visible])

    await card_dialog.command("list")

    assert card_dialog.outcome.text == (
        "Вы следите за товарами: 2.\nЦены на 14:05\nЦена без учёта персональных скидок."
    )
    assert rows(card_dialog.outcome)[:2] == [
        [(f"{_STATUS} · Скрытый Ozon", "pcard:5")],
        [(f"🕓 · 1{NB}755{NB}₽ · Видимый WB", "pcard:6")],
    ]


async def test_list_with_only_hidden_stale_price_has_no_date_or_disclaimer(
    card_dialog: _Dialog, card_service: MagicMock
) -> None:
    hidden = _marked().product
    hidden.wb_size_id = 42
    hidden.wb_size_name = "42 EU"
    hidden.product_name = "Ботинки"
    card_service.list_page.return_value = page_of([hidden])

    await card_dialog.command("list")

    assert card_dialog.outcome.text == "Вы следите за товарами: 1."
    assert rows(card_dialog.outcome) == [
        [(f"{_STATUS} · Ботинки · Размер: 42 EU", "pcard:5")],
        [("🔄 Обновить цены", "lref:1")],
        [("➕ Добавить товар", "menu:add"), ("Главное меню", "menu:start")],
    ]
