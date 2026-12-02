"""Tests for the /list keyboards and callback factories (PAB-070 AC8, AC10, AC11)."""

from datetime import UTC
from datetime import datetime

import pytest
from pydantic import ValidationError

from app.bot import texts
from app.bot.keyboards import CB_LIST_PREFIXES
from app.bot.keyboards import AlertAddCb
from app.bot.keyboards import AlertEditCb
from app.bot.keyboards import AlertRemoveCb
from app.bot.keyboards import EditCancelCb
from app.bot.keyboards import ListPageCb
from app.bot.keyboards import ListRefreshCb
from app.bot.keyboards import ProductCardCb
from app.bot.keyboards import ProductClearStockCb
from app.bot.keyboards import ProductRefreshCb
from app.bot.keyboards import ProductRemoveCb
from app.bot.keyboards import duplicate_exit_keyboard
from app.bot.keyboards import edit_cancel_keyboard
from app.bot.keyboards import nav_keyboard
from app.bot.keyboards import nav_row
from app.bot.keyboards import no_buttons_keyboard
from app.bot.keyboards import product_card_keyboard
from app.bot.keyboards import product_list_keyboard
from app.domain.money import MAX_PRICE_KOPECKS
from app.models.alert import Alert
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.models.product import Product
from app.services.tracking import ProductPage

_NB = "\u00a0"
_MAX_ID = 2_147_483_647
_CARD_NAV_ROW = [("← К списку", "menu:list"), ("Главное меню", "menu:start")]
_CARD_PAGE1_NAV_ROW = [("← К списку", "lpage:1"), ("Главное меню", "menu:start")]
_NAV_ROW = [("➕ Добавить товар", "menu:add"), ("Главное меню", "menu:start")]
_LIST_REFRESH_ROW = [("🔄 Обновить цены", "lref:1")]
_CARD_REFRESH_ROW = [("🔄 Обновить цену", "pref:4")]
_CARD_MARK_ROW = [("Отметить: нет в наличии", "pmark:4")]


def _product(product_id: int, name: str = "Item", price: int = 199_000) -> Product:
    return Product(
        id=product_id,
        user_id=1,
        marketplace=Marketplace.wb,
        article=product_id,
        product_name=name,
        current_price=price,
    )


def _alert(alert_id: int, direction: AlertDirection, target: int) -> Alert:
    return Alert(
        id=alert_id, user_id=1, product_id=1, target_price=target, direction=direction
    )


def _page(
    products: list[Product], page: int = 1, pages: int = 1, total: int | None = None
) -> ProductPage:
    return ProductPage(
        products=tuple(products),
        total=len(products) if total is None else total,
        page=page,
        pages=pages,
    )


def _kb(page: ProductPage) -> list[list[tuple[str, str | None]]]:
    return [
        [(b.text, b.callback_data) for b in row]
        for row in product_list_keyboard(page).inline_keyboard
    ]


def test_list_keyboard_has_one_button_per_product_with_name_and_price() -> None:
    rows = product_list_keyboard(
        _page([_product(7, "Кроссовки", 199_000), _product(9, "Шапка", 50)])
    ).inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        [(f"1{_NB}990{_NB}₽ · Кроссовки", "pcard:7")],
        [(f"0,50{_NB}₽ · Шапка", "pcard:9")],
        _LIST_REFRESH_ROW,
        _NAV_ROW,
    ]


def test_list_keyboard_cuts_a_long_name_to_forty_characters_with_ellipsis() -> None:
    button = product_list_keyboard(_page([_product(1, "я" * 100)])).inline_keyboard[0][
        0
    ]

    assert button.text == f"1{_NB}990{_NB}₽ · " + "я" * 39 + "…"


@pytest.mark.parametrize(
    ("marketplace", "failure"),
    [
        (Marketplace.wb, ProductFailure.not_found),
        (Marketplace.wb, ProductFailure.blocked),
        (Marketplace.wb, ProductFailure.transport_error),
        (Marketplace.wb, ProductFailure.bad_payload),
        (Marketplace.ozon, ProductFailure.not_found),
        (Marketplace.ozon, ProductFailure.transport_error),
        (Marketplace.ozon, ProductFailure.bad_payload),
        (Marketplace.ozon, None),
    ],
)
@pytest.mark.parametrize(
    ("price", "label"), [(199_000, f"1{_NB}990{_NB}₽ · "), (0, "")]
)
def test_list_button_stays_neutral_without_ozon_access_failure_or_stock_status(
    marketplace: Marketplace, failure: ProductFailure | None, price: int, label: str
) -> None:
    product = _product(7, "Кроссовки", price)
    product.marketplace = marketplace
    product.last_failure = failure

    button = product_list_keyboard(_page([product])).inline_keyboard[0][0]

    assert (button.text, button.callback_data) == (f"{label}Кроссовки", "pcard:7")


@pytest.mark.parametrize("marketplace", [Marketplace.ozon, Marketplace.wb])
def test_list_button_of_an_out_of_stock_product_hides_even_a_stale_price(
    marketplace: Marketplace,
) -> None:
    product = _product(7, "Кроссовки", 199_000)
    product.marketplace = marketplace
    product.last_failure = ProductFailure.out_of_stock

    button = product_list_keyboard(_page([product]), stale_ids={7}).inline_keyboard[0][
        0
    ]

    assert (button.text, button.callback_data) == (
        "Нет в наличии · Кроссовки",
        "pcard:7",
    )


def test_list_button_keeps_the_size_but_not_the_stale_price_for_out_of_stock() -> None:
    product = _product(7, "Кроссовки", 199_000)
    product.last_failure = ProductFailure.out_of_stock
    product.wb_size_id = 56
    product.wb_size_name = "42"

    button = product_list_keyboard(_page([product]), stale_ids={7}).inline_keyboard[0][
        0
    ]

    assert (button.text, button.callback_data) == (
        "Нет в наличии · Кроссовки · Размер: 42",
        "pcard:7",
    )


def test_list_button_of_a_product_that_is_not_stale_has_no_marker() -> None:
    button = product_list_keyboard(_page([_product(7)]), stale_ids={8}).inline_keyboard[
        0
    ][0]

    assert button.text == f"1{_NB}990{_NB}₽ · Item"
    assert texts.STALE_PRICE_MARKER not in button.text


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        (199_000, f"Ozon: сбой доступа · было 1{_NB}990{_NB}₽ · Кроссовки"),
        (0, "Ozon: сбой доступа · Кроссовки"),
        (-1, "Ozon: сбой доступа · Кроссовки"),
    ],
)
def test_ozon_access_failure_button_with_no_stamp_shows_only_the_known_details(
    price: int, expected: str
) -> None:
    product = _product(7, "Кроссовки", price)
    product.marketplace = Marketplace.ozon
    product.last_failure = ProductFailure.blocked

    button = product_list_keyboard(_page([product])).inline_keyboard[0][0]

    assert (button.text, button.callback_data) == (expected, "pcard:7")


def test_list_button_of_a_failed_product_without_a_price_has_no_amount() -> None:
    product = _product(7, "Кроссовки", 0)
    product.last_failure = ProductFailure.out_of_stock

    button = product_list_keyboard(_page([product])).inline_keyboard[0][0]

    assert button.text == "Нет в наличии · Кроссовки"
    assert "₽" not in button.text


def test_list_keyboard_button_starts_with_the_price_and_a_middle_dot_separator() -> (
    None
):
    button = product_list_keyboard(_page([_product(1, "Кроссовки")])).inline_keyboard[
        0
    ][0]

    assert button.text == f"1{_NB}990{_NB}₽ \u00b7 Кроссовки"
    assert "\u2022" not in button.text
    assert " — " not in button.text


def test_list_keyboard_keeps_a_forty_character_name_intact() -> None:
    button = product_list_keyboard(_page([_product(1, "я" * 40)])).inline_keyboard[0][0]

    assert button.text == f"1{_NB}990{_NB}₽ · " + "я" * 40


def test_list_keyboard_collapses_whitespace_and_newlines_in_the_name() -> None:
    button = product_list_keyboard(
        _page([_product(1, "a \n\n  b\tc")])
    ).inline_keyboard[0][0]

    assert button.text == f"1{_NB}990{_NB}₽ · a b c"


def test_list_keyboard_without_products_is_only_the_navigation_row() -> None:
    rows = product_list_keyboard(_page([])).inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [_NAV_ROW]


def test_card_keyboard_has_alerts_then_mark_refresh_add_stop_tracking_nav() -> None:
    rows = product_card_keyboard(
        4,
        [
            _alert(11, AlertDirection.below, 100_000),
            _alert(12, AlertDirection.above, 300_000),
        ],
        1,
    ).inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        [(f"✏️ 1{_NB}000{_NB}₽", "aedit:11:4"), ("🗑 Убрать", "adel:11:4")],
        [(f"✏️ 3{_NB}000{_NB}₽", "aedit:12:4"), ("🗑 Убрать", "adel:12:4")],
        _CARD_MARK_ROW,
        _CARD_REFRESH_ROW,
        [(texts.ADD_ALERT_BUTTON_TEXT, "aadd:4")],
        [(texts.STOP_TRACKING_BUTTON_TEXT, "pdel:4")],
        _CARD_PAGE1_NAV_ROW,
    ]


def test_card_keyboard_shows_arrows_only_on_buttons_with_a_same_amount_twin() -> None:
    rows = product_card_keyboard(
        4,
        [
            _alert(11, AlertDirection.below, 100_000),
            _alert(12, AlertDirection.above, 100_000),
            _alert(13, AlertDirection.below, 50_000),
        ],
        1,
    ).inline_keyboard

    assert [[b.text for b in row] for row in rows[:3]] == [
        [f"✏️ 📉 1{_NB}000{_NB}₽", "🗑 Убрать"],
        [f"✏️ 📈 1{_NB}000{_NB}₽", "🗑 Убрать"],
        [f"✏️ 500{_NB}₽", "🗑 Убрать"],
    ]


def test_card_keyboard_without_alerts_starts_with_stock_mark() -> None:
    rows = product_card_keyboard(4, [], 1).inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        _CARD_MARK_ROW,
        _CARD_REFRESH_ROW,
        [(texts.ADD_ALERT_BUTTON_TEXT, "aadd:4")],
        [(texts.STOP_TRACKING_BUTTON_TEXT, "pdel:4")],
        _CARD_PAGE1_NAV_ROW,
    ]


def test_card_keyboard_callbacks_fit_the_telegram_limit_at_the_largest_ids() -> None:
    rows = product_card_keyboard(
        _MAX_ID, [_alert(_MAX_ID, AlertDirection.below, 100_000)], 1
    ).inline_keyboard

    data = [b.callback_data for row in rows for b in row]
    assert data[:2] == [f"aedit:{_MAX_ID}:{_MAX_ID}", f"adel:{_MAX_ID}:{_MAX_ID}"]
    assert all(d is not None and len(d.encode()) <= 64 for d in data)


@pytest.mark.parametrize(
    ("marked_at", "encoded"),
    [
        (datetime(1, 1, 1, tzinfo=UTC), "0"),
        (datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC), "315537897599999999"),
    ],
)
def test_undo_callback_roundtrips_exact_timestamp_at_payload_boundaries(
    marked_at: datetime, encoded: str
) -> None:
    keyboard = product_card_keyboard(_MAX_ID, [], 1, manual_out_of_stock_at=marked_at)
    (undo,) = keyboard.inline_keyboard[0]
    assert undo.text == "Снять отметку"
    assert undo.callback_data == f"punmark:2147483647:{encoded}"
    assert len(undo.callback_data.encode("utf-8")) <= 64
    parsed = ProductClearStockCb.unpack(undo.callback_data)
    assert parsed.product_id == _MAX_ID
    assert parsed.marked_at == marked_at
    assert parsed.marked_at.tzinfo is UTC


def test_card_keyboard_keeps_the_alert_order_edit_button_first_in_each_row() -> None:
    alerts = [
        _alert(21, AlertDirection.below, 100_000),
        _alert(22, AlertDirection.above, 300_000),
        _alert(23, AlertDirection.below, 50_000),
    ]

    data = [
        [b.callback_data for b in row]
        for row in product_card_keyboard(4, alerts, 1).inline_keyboard[:-5]
    ]

    assert data == [
        ["aedit:21:4", "adel:21:4"],
        ["aedit:22:4", "adel:22:4"],
        ["aedit:23:4", "adel:23:4"],
    ]


def test_edit_cancel_keyboard_is_a_single_cancel_button() -> None:
    rows = edit_cancel_keyboard(5).inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        [(texts.CANCEL_BUTTON_TEXT, "ecancel:5")]
    ]


def test_edit_prefix_is_a_list_prefix_so_a_broken_payload_gets_the_stale_reply() -> (
    None
):
    assert "aedit" in CB_LIST_PREFIXES


def test_nav_keyboard_is_exactly_the_card_navigation_row() -> None:
    rows = nav_keyboard().inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [_CARD_NAV_ROW]


def test_callback_payloads_fit_the_telegram_limit_at_the_largest_id() -> None:
    packed = [
        ProductCardCb(product_id=_MAX_ID).pack(),
        AlertRemoveCb(alert_id=_MAX_ID, product_id=_MAX_ID).pack(),
        AlertEditCb(alert_id=_MAX_ID, product_id=_MAX_ID).pack(),
        ProductRemoveCb(product_id=_MAX_ID).pack(),
    ]

    assert packed == [
        f"pcard:{_MAX_ID}",
        f"adel:{_MAX_ID}:{_MAX_ID}",
        f"aedit:{_MAX_ID}:{_MAX_ID}",
        f"pdel:{_MAX_ID}",
    ]
    assert all(len(p.encode()) <= 64 for p in packed)


@pytest.mark.parametrize("bad", [0, -1, _MAX_ID + 1])
def test_callback_factories_reject_ids_outside_the_int4_range(bad: int) -> None:
    with pytest.raises(ValidationError):
        ProductCardCb(product_id=bad)
    with pytest.raises(ValidationError):
        AlertRemoveCb(alert_id=bad, product_id=1)
    with pytest.raises(ValidationError):
        AlertRemoveCb(alert_id=1, product_id=bad)
    with pytest.raises(ValidationError):
        AlertEditCb(alert_id=bad, product_id=1)
    with pytest.raises(ValidationError):
        AlertEditCb(alert_id=1, product_id=bad)
    with pytest.raises(ValidationError):
        ProductRemoveCb(product_id=bad)


@pytest.mark.parametrize("good", [1, _MAX_ID])
def test_callback_factories_accept_the_range_boundaries(good: int) -> None:
    assert ProductCardCb(product_id=good).product_id == good
    cb = AlertRemoveCb(alert_id=good, product_id=good)
    assert (cb.alert_id, cb.product_id) == (good, good)
    edit = AlertEditCb(alert_id=good, product_id=good)
    assert (edit.alert_id, edit.product_id) == (good, good)
    assert ProductRemoveCb(product_id=good).product_id == good


# --- PAB-096: "Добавить порог" and the typed edit "Отмена" ------------------------


def _flat(product_id: int, alerts: list[Alert]) -> list[tuple[str, str | None]]:
    rows = product_card_keyboard(product_id, alerts, 1).inline_keyboard
    return [(b.text, b.callback_data) for row in rows for b in row]


@pytest.mark.parametrize("count", [0, 1, 3])
def test_card_keyboard_has_exactly_one_add_button_after_the_alert_rows_before_stop(
    count: int,
) -> None:
    alerts = [_alert(30 + i, AlertDirection.below, 100_000 + i) for i in range(count)]

    flat = _flat(4, alerts)

    add = [i for i, (text, _) in enumerate(flat) if text == texts.ADD_ALERT_BUTTON_TEXT]
    stop = [i for i, (_, data) in enumerate(flat) if data == "pdel:4"]
    alert_rows = [
        i for i, (_, data) in enumerate(flat) if (data or "")[:4] in ("aedi", "adel")
    ]
    assert len(add) == 1
    assert flat[add[0]] == ("➕ Добавить порог", "aadd:4")
    assert add[0] == stop[0] - 1
    assert all(i < add[0] for i in alert_rows)
    assert len(alert_rows) == 2 * count


def test_add_and_edit_cancel_payloads_fit_the_telegram_limit_at_the_largest_id() -> (
    None
):
    packed = [
        AlertAddCb(product_id=_MAX_ID).pack(),
        EditCancelCb(product_id=_MAX_ID).pack(),
    ]
    keyboard = edit_cancel_keyboard(_MAX_ID).inline_keyboard

    assert packed == [f"aadd:{_MAX_ID}", f"ecancel:{_MAX_ID}"]
    assert all(len(p.encode()) <= 64 for p in packed)
    assert [[b.callback_data for b in row] for row in keyboard] == [
        [f"ecancel:{_MAX_ID}"]
    ]


@pytest.mark.parametrize("bad", [0, -1, _MAX_ID + 1])
def test_add_and_edit_cancel_factories_reject_ids_outside_the_int4_range(
    bad: int,
) -> None:
    with pytest.raises(ValidationError):
        AlertAddCb(product_id=bad)
    with pytest.raises(ValidationError):
        EditCancelCb(product_id=bad)


@pytest.mark.parametrize("good", [1, _MAX_ID])
def test_add_and_edit_cancel_factories_accept_the_range_boundaries(good: int) -> None:
    assert AlertAddCb(product_id=good).product_id == good
    assert EditCancelCb(product_id=good).product_id == good


def test_add_and_edit_cancel_prefixes_are_list_prefixes_with_the_legacy_one() -> None:
    assert {"aadd", "ecancel", "edit:cancel"} <= set(CB_LIST_PREFIXES)


# --- PAB-098: one row per threshold, duplicate-exit keyboard ----------------------


@pytest.mark.parametrize("count", [0, 1, 2, 5])
def test_card_keyboard_has_five_control_rows_and_two_buttons_per_alert_row(
    count: int,
) -> None:
    alerts = [_alert(40 + i, AlertDirection.below, 100_000 + i) for i in range(count)]

    rows = product_card_keyboard(4, alerts, 1).inline_keyboard

    assert len(rows) == count + 5
    for i, row in enumerate(rows[:count]):
        assert [b.callback_data for b in row] == [
            f"aedit:{40 + i}:4",
            f"adel:{40 + i}:4",
        ]
        assert row[0].text.startswith("✏️ ")
        assert row[1].text == "🗑 Убрать"
    assert [len(row) for row in rows[count:]] == [1, 1, 1, 1, 2]


def test_card_keyboard_arrow_stands_only_on_the_matching_amounts() -> None:
    rows = product_card_keyboard(
        4,
        [
            _alert(11, AlertDirection.below, 100_000),
            _alert(12, AlertDirection.above, 100_000),
            _alert(13, AlertDirection.above, 200_000),
        ],
        1,
    ).inline_keyboard

    assert [row[0].text for row in rows[:3]] == [
        f"✏️ 📉 1{_NB}000{_NB}₽",
        f"✏️ 📈 1{_NB}000{_NB}₽",
        f"✏️ 2{_NB}000{_NB}₽",
    ]


def test_card_keyboard_edit_label_at_the_maximum_price_with_arrow_fits_20_chars() -> (
    None
):
    rows = product_card_keyboard(
        4,
        [
            _alert(11, AlertDirection.below, MAX_PRICE_KOPECKS),
            _alert(12, AlertDirection.above, MAX_PRICE_KOPECKS),
        ],
        1,
    ).inline_keyboard

    labels = [row[0].text for row in rows[:2]]
    assert labels[0] == f"✏️ 📉 21{_NB}474{_NB}836,47{_NB}₽"
    assert all(len(label) <= 20 for label in labels)


def test_duplicate_exit_keyboard_is_list_row_then_main_menu_row() -> None:
    rows = duplicate_exit_keyboard().inline_keyboard

    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        [("← К списку товаров", "dlg:list")],
        [("Главное меню", "dlg:menu")],
    ]


# --- PAB-100: refresh buttons -----------------------------------------------------


def test_list_keyboard_without_products_has_no_refresh_button() -> None:
    data = [
        b.callback_data
        for row in product_list_keyboard(_page([])).inline_keyboard
        for b in row
    ]

    assert not any((d or "").startswith(("lref", "list:")) for d in data)


def test_list_keyboard_puts_the_refresh_row_between_products_and_navigation() -> None:
    rows = product_list_keyboard(_page([_product(1)])).inline_keyboard

    assert [[b.callback_data for b in row] for row in rows] == [
        ["pcard:1"],
        ["lref:1"],
        ["menu:add", "menu:start"],
    ]


def test_card_keyboard_puts_the_refresh_row_directly_above_the_add_threshold_row() -> (
    None
):
    rows = product_card_keyboard(4, [_alert(11, AlertDirection.below, 100_000)], 1)
    flat = [[(b.text, b.callback_data) for b in row] for row in rows.inline_keyboard]

    add = flat.index([("➕ Добавить порог", "aadd:4")])
    assert flat[add - 1] == [("🔄 Обновить цену", "pref:4")]


def test_refresh_payload_fits_the_telegram_limit_at_the_largest_id() -> None:
    packed = ProductRefreshCb(product_id=_MAX_ID).pack()

    assert packed == f"pref:{_MAX_ID}"
    assert len(packed.encode()) <= 64


@pytest.mark.parametrize("bad", [0, -1, _MAX_ID + 1])
def test_refresh_factory_rejects_ids_outside_the_int4_range(bad: int) -> None:
    with pytest.raises(ValidationError):
        ProductRefreshCb(product_id=bad)


@pytest.mark.parametrize("good", [1, _MAX_ID])
def test_refresh_factory_accepts_the_range_boundaries(good: int) -> None:
    assert ProductRefreshCb(product_id=good).product_id == good


def test_refresh_prefix_is_a_list_prefix_so_a_broken_payload_gets_the_stale_reply() -> (
    None
):
    assert "pref" in CB_LIST_PREFIXES


def test_no_buttons_keyboard_is_an_empty_markup_not_none() -> None:
    markup = no_buttons_keyboard()

    assert markup.inline_keyboard == []


# --- PAB-108: paged list keyboard, page callbacks, card back button -----------------

_PREV = "◀"
_NEXT = "▶"


def _products(first: int, count: int) -> list[Product]:
    return [_product(i) for i in range(first, first + count)]


def test_list_keyboard_with_ten_products_has_no_navigation_row() -> None:
    rows = _kb(_page(_products(1, 10)))

    assert len(rows) == 10 + 2
    assert rows[-2:] == [_LIST_REFRESH_ROW, _NAV_ROW]


def test_list_keyboard_without_products_on_the_only_page_is_just_add_and_menu() -> None:
    assert _kb(_page([])) == [_NAV_ROW]


def test_list_keyboard_first_of_two_pages_has_only_the_next_arrow() -> None:
    rows = _kb(_page(_products(1, 10), page=1, pages=2, total=11))

    assert len(rows) == 10 + 3
    assert rows[10] == [(_NEXT, "lpage:2")]
    assert rows[11] == _LIST_REFRESH_ROW
    assert rows[12] == _NAV_ROW


def test_list_keyboard_last_of_two_pages_has_only_the_previous_arrow() -> None:
    rows = _kb(_page(_products(11, 1), page=2, pages=2, total=11))

    assert rows == [
        [(f"1{_NB}990{_NB}₽ · Item", "pcard:11")],
        [(_PREV, "lpage:1")],
        [("🔄 Обновить цены", "lref:2")],
        _NAV_ROW,
    ]


def test_list_keyboard_middle_page_has_both_arrows_in_one_row_prev_first() -> None:
    rows = _kb(_page(_products(11, 10), page=2, pages=3, total=23))

    assert rows[10] == [(_PREV, "lpage:1"), (_NEXT, "lpage:3")]
    assert rows[11] == [("🔄 Обновить цены", "lref:2")]


def test_list_keyboard_lists_only_the_products_of_the_page_in_given_order() -> None:
    rows = _kb(_page(_products(21, 3), page=3, pages=3, total=23))

    assert [r[0][1] for r in rows[:3]] == ["pcard:21", "pcard:22", "pcard:23"]


def test_list_keyboard_refresh_button_carries_the_current_page() -> None:
    rows = _kb(_page(_products(21, 3), page=3, pages=3, total=23))

    assert ("🔄 Обновить цены", "lref:3") in rows[-2]


def test_list_page_payloads_fit_the_telegram_limit_at_the_largest_page() -> None:
    packed = [ListPageCb(page=10_000).pack(), ListRefreshCb(page=10_000).pack()]

    assert packed == ["lpage:10000", "lref:10000"]
    assert all(len(p.encode()) <= 64 for p in packed)


@pytest.mark.parametrize("bad", [0, -1, 10_001])
def test_list_page_factories_reject_pages_outside_one_to_ten_thousand(bad: int) -> None:
    with pytest.raises(ValidationError):
        ListPageCb(page=bad)
    with pytest.raises(ValidationError):
        ListRefreshCb(page=bad)


@pytest.mark.parametrize("good", [1, 10_000])
def test_list_page_factories_accept_the_range_boundaries(good: int) -> None:
    assert ListPageCb(page=good).page == good
    assert ListRefreshCb(page=good).page == good


def test_page_prefixes_are_list_prefixes_so_a_broken_payload_gets_the_stale_reply() -> (
    None
):
    assert {"lpage", "lref"} <= set(CB_LIST_PREFIXES)


def test_card_keyboard_back_button_leads_to_the_given_list_page() -> None:
    rows = product_card_keyboard(4, [], 2).inline_keyboard

    assert [(b.text, b.callback_data) for b in rows[-1]] == [
        ("← К списку", "lpage:2"),
        ("Главное меню", "menu:start"),
    ]


def test_nav_row_without_a_page_keeps_the_pageless_list_callback() -> None:
    assert [(b.text, b.callback_data) for b in nav_row()] == _CARD_NAV_ROW
