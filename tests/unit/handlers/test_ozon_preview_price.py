"""Verify Ozon price labels and the unchanged draft through the dispatcher."""

from datetime import UTC
from datetime import datetime
from unittest.mock import MagicMock

import pytest

import app.handlers.add_product as add_product_module
from app.bot.keyboards import CB_ADD_CONFIRM
from app.bot.keyboards import CB_MENU_ADD
from app.bot.keyboards import AddArticleCb
from app.bot.keyboards import AddRefCb
from app.bot.keyboards import AddShortLinkCb
from app.bot.states import AddProduct
from app.domain.links import ProductRef
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.schemas.marketplace import MarketplaceProductData
from app.services.tracking import ArticlePreview
from tests.unit.conftest import sent_message_id
from tests.unit.handlers.add_dialog_support import _USER
from tests.unit.handlers.add_dialog_support import _Dialog

_ARTICLE = 3_593_896_354
_CODE = "Example9"
_FULL_LINK = f"https://www.ozon.ru/product/{_ARTICLE}/"
_STAMP = datetime(2026, 12, 1, 10, tzinfo=UTC)
_NAME = "Лонгслив"
_MENU_ID = 100
_INPUT_ID = 101
_DISCLAIMER = "Цена без учёта персональных скидок."


class _FrozenClock:
    fromisoformat = staticmethod(datetime.fromisoformat)

    @staticmethod
    def now(tz: object = None) -> datetime:
        assert tz is UTC
        return _STAMP


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "query", "short_link", "bare_article"),
    [
        pytest.param("command", _FULL_LINK, False, False, id="text-full-link"),
        pytest.param(
            "command", f"https://ozon.ru/t/{_CODE}", True, False, id="text-short-link"
        ),
        pytest.param("command", str(_ARTICLE), False, True, id="text-bare-article"),
        pytest.param("menu", _FULL_LINK, False, False, id="menu-full-link"),
        pytest.param(
            "callback",
            AddRefCb(marketplace=Marketplace.ozon, article=_ARTICLE).pack(),
            False,
            False,
            id="button-full-link",
        ),
        pytest.param(
            "callback",
            AddShortLinkCb(code=_CODE).pack(),
            True,
            False,
            id="button-short-link",
        ),
        pytest.param(
            "callback",
            AddArticleCb(article=_ARTICLE).pack(),
            False,
            True,
            id="button-bare-article",
        ),
    ],
)
@pytest.mark.parametrize(
    ("is_card", "price", "price_line", "confirm_line", "condition"),
    [
        pytest.param(
            True,
            47_100,
            "Текущая цена по карте Ozon: 471\u00a0₽",
            "Текущая цена: 471\u00a0₽",
            "Сообщу, когда цена станет выше 480\u00a0₽.",
            id="card",
        ),
        pytest.param(
            False,
            49_500,
            "Текущая цена без карты Ozon: 495\u00a0₽",
            "Текущая цена: 495\u00a0₽",
            "Сообщу, когда цена станет ниже 480\u00a0₽.",
            id="regular",
        ),
    ],
)
async def test_fresh_price_label_and_amount_survive_each_entry_to_confirmation(
    card_dialog: _Dialog,
    card_service: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    query: str,
    short_link: bool,
    bare_article: bool,
    is_card: bool,
    price: int,
    price_line: str,
    confirm_line: str,
    condition: str,
) -> None:
    monkeypatch.setattr(add_product_module, "datetime", _FrozenClock)
    product = MarketplaceProductData(
        name=_NAME, price=price, is_ozon_card_price=is_card
    )
    card_service.find_tracked_product.return_value = None
    card_service.find_tracked_article.return_value = None
    card_service.resolve_short_link.return_value = ProductRef(
        Marketplace.ozon, _ARTICLE
    )
    card_service.preview.return_value = product
    card_service.preview_article.return_value = ArticlePreview(
        Marketplace.ozon, product
    )
    card_service.add_tracking.return_value.direction = (
        AlertDirection.above if is_card else AlertDirection.below
    )

    if entry == "callback":
        await card_dialog.press(query, message_id=_INPUT_ID)
        prompt = {}
    else:
        if entry == "menu":
            await card_dialog.press(CB_MENU_ADD, message_id=_MENU_ID)
            prompt = {"prompt_message_id": _MENU_ID}
        else:
            await card_dialog.command("add")
            prompt = {"prompt_message_id": sent_message_id(0)}
        assert await card_dialog.state() == AddProduct.waiting_link.state
        await card_dialog.say(query, message_id=_INPUT_ID)

    if short_link:
        card_service.resolve_short_link.assert_awaited_once_with(_CODE)
    else:
        card_service.resolve_short_link.assert_not_called()
    if bare_article:
        card_service.preview_article.assert_awaited_once_with(_USER, _ARTICLE)
        card_service.preview.assert_not_called()
    else:
        card_service.preview.assert_awaited_once_with(_USER, Marketplace.ozon, _ARTICLE)
        card_service.preview_article.assert_not_called()
    assert card_dialog.outcome.text is not None
    assert card_dialog.outcome.text.splitlines()[:4] == [
        "Нашёл товар на Ozon:",
        _NAME,
        price_line,
        _DISCLAIMER,
    ]
    assert await card_dialog.state() == AddProduct.waiting_target_price.state
    draft = {
        **prompt,
        "link_message_id": _INPUT_ID,
        "wb_size_id": 0,
        "wb_size_name": None,
        "price_unknown": False,
        "direction": None,
        "marketplace": "ozon",
        "article": _ARTICLE,
        "product_name": _NAME,
        "current_price": price,
        "price_fetched_at": "2026-12-01T10:00:00+00:00",
    }
    assert await card_dialog.data() == draft
    card_service.add_tracking.assert_not_called()

    await card_dialog.say("480", message_id=102)

    assert card_dialog.sent[-1].text.splitlines()[2:] == [
        confirm_line,
        condition,
        _DISCLAIMER,
    ]
    confirm_id = sent_message_id(len(card_dialog.sent) - 1)
    assert await card_dialog.state() == AddProduct.confirming.state
    assert await card_dialog.data() == {
        **draft,
        "target_price": 48_000,
        "confirm_message_id": confirm_id,
    }

    await card_dialog.press(CB_ADD_CONFIRM, message_id=confirm_id)

    card_service.add_tracking.assert_awaited_once_with(
        _USER,
        Marketplace.ozon,
        _ARTICLE,
        _NAME,
        price,
        48_000,
        price_fetched_at=_STAMP,
    )
    assert await card_dialog.state() is None
    assert await card_dialog.data() == {}
