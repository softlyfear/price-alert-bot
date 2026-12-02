"""Inline keyboards of the Telegram bot.

The /add dialog's ``callback_data`` values are constants without
identifiers: the dialog data lives in the FSM storage, never in the callback
payload. The /list keyboards use typed ``CallbackData`` with bounded IDs.
"""

from collections import Counter
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Final

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton
from aiogram.types import InlineKeyboardMarkup
from pydantic import Field

from app.bot import texts
from app.domain.links import MAX_ARTICLE
from app.domain.money import format_price
from app.models.alert import Alert
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.models.product import Product
from app.services.tracking import ProductPage

CB_ADD_CONFIRM: Final[str] = "add:confirm"
CB_ADD_CANCEL: Final[str] = "add:cancel"
CB_EDIT_CANCEL: Final[str] = "edit:cancel"
CB_NOTICE_MENU: Final[str] = "notice:menu"

CB_DLG_PREFIX: Final[str] = "dlg:"
CB_DLG_LIST: Final[str] = "dlg:list"
CB_DLG_MENU: Final[str] = "dlg:menu"
CB_DLG_ALL: Final[frozenset[str]] = frozenset({CB_DLG_LIST, CB_DLG_MENU})

CB_MENU_PREFIX: Final[str] = "menu:"
CB_MENU_ADD: Final[str] = "menu:add"
CB_MENU_LIST: Final[str] = "menu:list"
CB_MENU_HELP: Final[str] = "menu:help"
CB_MENU_START: Final[str] = "menu:start"
CB_LIST_REFRESH: Final[str] = "list:refresh"
CB_MENU_ALL: Final[frozenset[str]] = frozenset(
    {CB_MENU_ADD, CB_MENU_LIST, CB_MENU_HELP, CB_MENU_START}
)

# Primary keys are int4 (PostgreSQL ``Integer``).
_MAX_ID: Final[int] = 2_147_483_647
# Upper bound of a list page number in a callback payload (user input).
_MAX_PAGE: Final[int] = 10_000
_MAX_NAME_IN_BUTTON: Final[int] = 40
# An exact UTC mark token, without float rounding or a ':' separator in the value.
_MARK_EPOCH: Final[datetime] = datetime.min.replace(tzinfo=UTC)
_MICROSECOND: Final[timedelta] = timedelta(microseconds=1)
_MAX_MARK_US: Final[int] = (
    datetime.max.replace(tzinfo=UTC) - _MARK_EPOCH
) // _MICROSECOND
CB_LIST_PREFIXES: Final[tuple[str, ...]] = (
    "pcard",
    "ncard",
    "adel",
    "aedit",
    "aadd",
    "pdel",
    "pref",
    "pmark",
    "punmark",
    "ecancel",
    "lpage",
    "lref",
    CB_EDIT_CANCEL,
)


class ProductCardCb(CallbackData, prefix="pcard"):
    """Open the card of one product."""

    product_id: int = Field(ge=1, le=_MAX_ID)


class NoticeCardCb(CallbackData, prefix="ncard"):
    """Open the card of the product from a price notification."""

    product_id: int = Field(ge=1, le=_MAX_ID)


class AlertRemoveCb(CallbackData, prefix="adel"):
    """Remove one threshold; ``product_id`` is the card to redraw."""

    alert_id: int = Field(ge=1, le=_MAX_ID)
    product_id: int = Field(ge=1, le=_MAX_ID)


class AlertEditCb(CallbackData, prefix="aedit"):
    """Change one threshold; ``product_id`` is the card to redraw."""

    alert_id: int = Field(ge=1, le=_MAX_ID)
    product_id: int = Field(ge=1, le=_MAX_ID)


class AlertAddCb(CallbackData, prefix="aadd"):
    """Add one more threshold to the product of the card."""

    product_id: int = Field(ge=1, le=_MAX_ID)


class EditCancelCb(CallbackData, prefix="ecancel"):
    """Cancel the threshold edit; ``product_id`` ties it to its own dialog."""

    product_id: int = Field(ge=1, le=_MAX_ID)


class ProductRemoveCb(CallbackData, prefix="pdel"):
    """Stop tracking one product."""

    product_id: int = Field(ge=1, le=_MAX_ID)


class ProductRefreshCb(CallbackData, prefix="pref"):
    """Refresh the price of one product from its card."""

    product_id: int = Field(ge=1, le=_MAX_ID)


class ProductMarkStockCb(CallbackData, prefix="pmark"):
    product_id: int = Field(ge=1, le=_MAX_ID)


class ProductClearStockCb(CallbackData, prefix="punmark"):
    product_id: int = Field(ge=1, le=_MAX_ID)
    mark_us: int = Field(ge=0, le=_MAX_MARK_US)

    @property
    def marked_at(self) -> datetime:
        return _MARK_EPOCH + timedelta(microseconds=self.mark_us)


class ListPageCb(CallbackData, prefix="lpage"):
    """Open one page of the product list (1-based)."""

    page: int = Field(ge=1, le=_MAX_PAGE)


class ListRefreshCb(CallbackData, prefix="lref"):
    """Refresh all prices and stay on list page ``page``."""

    page: int = Field(ge=1, le=_MAX_PAGE)


class AddRefCb(CallbackData, prefix="addref"):
    """Start the /add link step with an already parsed product reference."""

    marketplace: Marketplace
    article: int = Field(ge=1, le=MAX_ARTICLE)


class AddWbSizeCb(CallbackData, prefix="addsz"):
    """Start tracking a specific Wildberries option."""

    article: int = Field(ge=1, le=MAX_ARTICLE)
    wb_size_id: int = Field(ge=1, le=MAX_ARTICLE)


class AddArticleCb(CallbackData, prefix="addart"):
    """Start the /add link step with a bare article: the marketplace is searched."""

    article: int = Field(ge=1, le=MAX_ARTICLE)


class AddShortLinkCb(CallbackData, prefix="addsl"):
    """Start the /add link step with an Ozon short link code (max 32 chars)."""

    code: str


class AddDirectionCb(CallbackData, prefix="adddir"):
    """Pick the threshold direction of a product that has no price yet."""

    direction: AlertDirection


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """Main menu: add a product, list, help."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(texts.MENU_ADD_BUTTON_TEXT, CB_MENU_ADD)],
            [
                _button(texts.MENU_LIST_BUTTON_TEXT, CB_MENU_LIST),
                _button(texts.MENU_HELP_BUTTON_TEXT, CB_MENU_HELP),
            ],
        ]
    )


def add_ref_keyboard(
    marketplace: Marketplace, article: int, *, wb_size_id: int = 0
) -> InlineKeyboardMarkup:
    """Offer to add the recognised product, or go to the main menu."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    texts.ADD_REF_BUTTON_TEXT,
                    (
                        AddWbSizeCb(article=article, wb_size_id=wb_size_id).pack()
                        if wb_size_id
                        else AddRefCb(marketplace=marketplace, article=article).pack()
                    ),
                )
            ],
            [_button(texts.MENU_MAIN_BUTTON_TEXT, CB_MENU_START)],
        ]
    )


def add_short_link_keyboard(code: str) -> InlineKeyboardMarkup:
    """Offer to add the product behind an Ozon short link, or go to the menu."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    texts.ADD_REF_BUTTON_TEXT,
                    AddShortLinkCb(code=code).pack(),
                )
            ],
            [_button(texts.MENU_MAIN_BUTTON_TEXT, CB_MENU_START)],
        ]
    )


def add_article_keyboard(article: int) -> InlineKeyboardMarkup:
    """Offer to add a bare-article product, or go to the main menu."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    texts.ADD_REF_BUTTON_TEXT,
                    AddArticleCb(article=article).pack(),
                )
            ],
            [_button(texts.MENU_MAIN_BUTTON_TEXT, CB_MENU_START)],
        ]
    )


def notice_keyboard(product_id: int) -> InlineKeyboardMarkup:
    """Buttons under a price notification: open the product, main menu."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    texts.NOTICE_OPEN_BUTTON_TEXT,
                    NoticeCardCb(product_id=product_id).pack(),
                )
            ],
            [_button(texts.MENU_MAIN_BUTTON_TEXT, CB_NOTICE_MENU)],
        ]
    )


def cancel_keyboard() -> InlineKeyboardMarkup:
    """Keyboard with a single cancel button."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.CANCEL_BUTTON_TEXT, callback_data=CB_ADD_CANCEL
                )
            ]
        ]
    )


def edit_cancel_keyboard(product_id: int) -> InlineKeyboardMarkup:
    """Keyboard of the threshold edit step: a single cancel button."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    texts.CANCEL_BUTTON_TEXT,
                    EditCancelCb(product_id=product_id).pack(),
                )
            ]
        ]
    )


def duplicate_exit_keyboard() -> InlineKeyboardMarkup:
    """Exit buttons of the duplicate-threshold screen; the dialog stays open."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(texts.LIST_BACK_TO_LIST_BUTTON_TEXT, CB_DLG_LIST)],
            [_button(texts.MENU_MAIN_BUTTON_TEXT, CB_DLG_MENU)],
        ]
    )


def direction_keyboard() -> InlineKeyboardMarkup:
    """Direction step of a product without a price: two choices and cancel."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    texts.ADD_DIRECTION_BELOW_BUTTON_TEXT,
                    AddDirectionCb(direction=AlertDirection.below).pack(),
                ),
                _button(
                    texts.ADD_DIRECTION_ABOVE_BUTTON_TEXT,
                    AddDirectionCb(direction=AlertDirection.above).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=texts.CANCEL_BUTTON_TEXT, callback_data=CB_ADD_CANCEL
                )
            ],
        ]
    )


def confirm_keyboard() -> InlineKeyboardMarkup:
    """Keyboard of the confirmation step."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.CONFIRM_BUTTON_TEXT, callback_data=CB_ADD_CONFIRM
                ),
                InlineKeyboardButton(
                    text=texts.CANCEL_BUTTON_TEXT, callback_data=CB_ADD_CANCEL
                ),
            ]
        ]
    )


def _short_name(name: str) -> str:
    """Collapse whitespace and cut the name to fit a button label."""
    flat = " ".join(name.split())
    if len(flat) > _MAX_NAME_IN_BUTTON:
        return flat[: _MAX_NAME_IN_BUTTON - 1] + "…"
    return flat


def list_shows_price(product: Product) -> bool:
    return (
        product.current_price > 0
        and product.manual_out_of_stock_at is None
        and product.last_failure is not ProductFailure.out_of_stock
    )


def list_shows_ozon_access_failure(product: Product) -> bool:
    return (
        product.marketplace is Marketplace.ozon
        and product.last_failure is ProductFailure.blocked
    )


def _product_button_text(
    product: Product, *, stale: bool, price_label: str | None
) -> str:
    name = (
        f"{_short_name(product.product_name)}"
        f"{texts.size_suffix(product.wb_size_id, product.wb_size_name)}"
    )
    if product.manual_out_of_stock_at is not None:
        return f"{texts.MANUAL_OUT_OF_STOCK_TEXT} · {name}"
    if list_shows_ozon_access_failure(product):
        return texts.ozon_blocked_button_text(
            name,
            price=product.current_price if list_shows_price(product) else None,
            price_label=price_label,
            stale=stale,
        )
    if list_shows_price(product):
        marker = f"{texts.STALE_PRICE_MARKER} · " if stale else ""
        return f"{marker}{format_price(product.current_price)} · {name}"
    status = texts.availability_short_text(product.last_failure)
    return f"{status} · {name}" if status is not None else name


def product_list_keyboard(
    page: ProductPage,
    *,
    stale_ids: Collection[int] = (),
    price_labels: Mapping[int, str] | None = None,
) -> InlineKeyboardMarkup:
    """One button per product of the page, nav row (if paged), refresh, menu.

    ``stale_ids`` are the products whose visible price the screen found older
    than two scheduler cycles; only prices can carry the ``🕓`` prefix.
    ``price_labels`` gives the per-product times for historical Ozon prices.
    """
    price_labels = price_labels or {}
    rows = [
        [
            InlineKeyboardButton(
                text=_product_button_text(
                    product,
                    stale=product.id in stale_ids,
                    price_label=price_labels.get(product.id),
                ),
                callback_data=ProductCardCb(product_id=product.id).pack(),
            )
        ]
        for product in page.products
    ]
    paging: list[InlineKeyboardButton] = []
    if page.page > 1:
        paging.append(
            _button(texts.LIST_PREV_BUTTON_TEXT, ListPageCb(page=page.page - 1).pack())
        )
    if page.page < page.pages:
        paging.append(
            _button(texts.LIST_NEXT_BUTTON_TEXT, ListPageCb(page=page.page + 1).pack())
        )
    if paging:
        rows.append(paging)
    if page.products:
        rows.append(
            [
                _button(
                    texts.REFRESH_LIST_BUTTON_TEXT,
                    ListRefreshCb(page=page.page).pack(),
                )
            ]
        )
    rows.append(
        [
            _button(texts.MENU_ADD_BUTTON_TEXT, CB_MENU_ADD),
            _button(texts.MENU_MAIN_BUTTON_TEXT, CB_MENU_START),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def no_buttons_keyboard() -> InlineKeyboardMarkup:
    """Empty keyboard: passing ``None`` to an edit would keep the old buttons."""
    return InlineKeyboardMarkup(inline_keyboard=[])


def nav_row(list_page: int | None = None) -> list[InlineKeyboardButton]:
    """Navigation row of a card-like screen: back to the list, main menu.

    ``list_page`` is the list page to return to; without it the button is the
    page-less ``menu:list`` (page 1).
    """
    back = CB_MENU_LIST if list_page is None else ListPageCb(page=list_page).pack()
    return [
        _button(texts.LIST_BACK_BUTTON_TEXT, back),
        _button(texts.MENU_MAIN_BUTTON_TEXT, CB_MENU_START),
    ]


def nav_keyboard() -> InlineKeyboardMarkup:
    """Keyboard with the navigation row only (no dead-end screens)."""
    return InlineKeyboardMarkup(inline_keyboard=[nav_row()])


def product_card_keyboard(
    product_id: int,
    alerts: Sequence[Alert],
    list_page: int,
    *,
    manual_out_of_stock_at: datetime | None = None,
) -> InlineKeyboardMarkup:
    """Per-alert rows, personal stock mark, refresh, add, stop and navigation."""
    amount_counts = Counter(alert.target_price for alert in alerts)
    rows: list[list[InlineKeyboardButton]] = []
    for alert in alerts:
        with_arrow = amount_counts[alert.target_price] > 1
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.edit_alert_button_text(
                        alert.direction, alert.target_price, with_arrow=with_arrow
                    ),
                    callback_data=AlertEditCb(
                        alert_id=alert.id, product_id=product_id
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text=texts.remove_alert_button_text(),
                    callback_data=AlertRemoveCb(
                        alert_id=alert.id, product_id=product_id
                    ).pack(),
                ),
            ]
        )
    if manual_out_of_stock_at is None:
        stock_button = _button(
            texts.MARK_OUT_OF_STOCK_BUTTON_TEXT,
            ProductMarkStockCb(product_id=product_id).pack(),
        )
    else:
        stock_button = _button(
            texts.CLEAR_OUT_OF_STOCK_BUTTON_TEXT,
            ProductClearStockCb(
                product_id=product_id,
                mark_us=(manual_out_of_stock_at - _MARK_EPOCH) // _MICROSECOND,
            ).pack(),
        )
    rows.append([stock_button])
    rows.append(
        [
            _button(
                texts.REFRESH_CARD_BUTTON_TEXT,
                ProductRefreshCb(product_id=product_id).pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=texts.ADD_ALERT_BUTTON_TEXT,
                callback_data=AlertAddCb(product_id=product_id).pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=texts.STOP_TRACKING_BUTTON_TEXT,
                callback_data=ProductRemoveCb(product_id=product_id).pack(),
            )
        ]
    )
    rows.append(nav_row(list_page))
    return InlineKeyboardMarkup(inline_keyboard=rows)
