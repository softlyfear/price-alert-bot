"""The /add dialog: link or article -> product card -> threshold -> confirm.

The handlers only parse input, call ``TrackingService`` and render replies.
Business rules (limit, duplicates) live in the service; domain exceptions are
mapped to Russian texts from ``app.bot.texts``. Callback payloads carry no
identifiers: the draft lives in FSM data, and every service call is scoped to
the Telegram user who sent the update.

Product names come from a marketplace (untrusted), so every message carrying
one is sent with ``parse_mode=None``.
"""

from collections.abc import Awaitable
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from enum import Enum
from typing import Any
from typing import NotRequired
from typing import TypedDict
from typing import assert_never
from zoneinfo import ZoneInfo

import httpx
from aiogram import BaseMiddleware
from aiogram import F
from aiogram import Router
from aiogram.client.default import Default
from aiogram.exceptions import TelegramAPIError
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery
from aiogram.types import InaccessibleMessage
from aiogram.types import InlineKeyboardMarkup
from aiogram.types import Message
from aiogram.types import TelegramObject
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.keyboards import CB_ADD_CANCEL
from app.bot.keyboards import CB_ADD_CONFIRM
from app.bot.keyboards import CB_MENU_ADD
from app.bot.keyboards import AddArticleCb
from app.bot.keyboards import AddDirectionCb
from app.bot.keyboards import AddRefCb
from app.bot.keyboards import AddShortLinkCb
from app.bot.keyboards import AddWbSizeCb
from app.bot.keyboards import cancel_keyboard
from app.bot.keyboards import confirm_keyboard
from app.bot.keyboards import direction_keyboard
from app.bot.keyboards import duplicate_exit_keyboard
from app.bot.keyboards import main_menu_keyboard
from app.bot.states import AddProduct
from app.bot.states import EditAlert
from app.domain.exceptions import DuplicateAlertError
from app.domain.exceptions import InvalidPriceInputError
from app.domain.exceptions import MarketplaceNotSupportedError
from app.domain.exceptions import MultipleProductRefsError
from app.domain.exceptions import ProductLimitExceededError
from app.domain.exceptions import ProductRefParseError
from app.domain.exceptions import TargetEqualsCurrentPriceError
from app.domain.links import MAX_ARTICLE
from app.domain.links import BareArticle
from app.domain.links import OzonShortLink
from app.domain.links import ProductQuery
from app.domain.links import ProductRef
from app.domain.links import extract_product_ref
from app.domain.links import ozon_short_link
from app.domain.money import rubles_to_kopecks
from app.domain.thresholds import choose_direction
from app.handlers.callback_reply import edit_callback_message
from app.handlers.callback_reply import reply_to_callback
from app.handlers.product_card import card_screen
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.schemas.marketplace import MarketplaceFetchResult
from app.services.tracking import ProductCard
from app.services.tracking import ShortLinkRefusal
from app.services.tracking import TrackingService

_KEY_MARKETPLACE = "marketplace"
_KEY_ARTICLE = "article"
_KEY_NAME = "product_name"
_KEY_CURRENT_PRICE = "current_price"
_KEY_TARGET_PRICE = "target_price"
_KEY_CONFIRM_MESSAGE_ID = "confirm_message_id"
_KEY_LINK_MESSAGE_ID = "link_message_id"
_KEY_PROMPT_MESSAGE_ID = "prompt_message_id"
_KEY_PRICE_FETCHED_AT = "price_fetched_at"
_KEY_WB_SIZE_ID = "wb_size_id"
_KEY_WB_SIZE_NAME = "wb_size_name"
_KEY_PRICE_UNKNOWN = "price_unknown"
_KEY_DIRECTION = "direction"
_KEY_PRODUCT_ID = "product_id"
_MAX_PRODUCT_ID = 2_147_483_647  # Same range as the product-card callbacks.


class _SizeKwargs(TypedDict):
    wb_size_id: NotRequired[int]
    wb_size_name: NotRequired[str | None]


class _DraftSource(Enum):
    link = "link"
    stale = "stale"


# aiogram's marker for "use the bot-wide parse_mode"; same as ``answer`` default.
_BOT_DEFAULT_PARSE_MODE = Default("parse_mode")

# Prevents a huge message from reaching the parser; the domain parser
# enforces its own, larger bound.
MAX_TEXT_LENGTH = 4096


class TrackingServiceMiddleware(BaseMiddleware):
    """Build ``TrackingService`` for the update -- the single assembly point.

    Needs ``session`` (from ``DbSessionMiddleware``) plus ``http_client``,
    ``max_products_per_user`` and ``client_factory`` (dispatcher workflow data)
    in ``data``; hands the service to the handler as ``tracking``.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Put a ``TrackingService`` into ``data`` and continue."""
        session: AsyncSession = data["session"]
        http_client: httpx.AsyncClient = data["http_client"]
        data["tracking"] = TrackingService(
            session=session,
            http_client=http_client,
            client_factory=data["client_factory"],
            max_products_per_user=data["max_products_per_user"],
        )
        return await handler(event, data)


def _failure_text(reason: FetchFailureReason) -> str:
    match reason:
        case (
            FetchFailureReason.not_found
            | FetchFailureReason.blocked
            | FetchFailureReason.transport_error
            | FetchFailureReason.bad_payload
            | FetchFailureReason.out_of_stock
        ):
            return texts.ADD_FETCH_FAILURE_TEXTS[reason]
        case _:
            assert_never(reason)


async def dismiss_link_prompt(
    progress: Message,
    state: FSMContext,
    *,
    keep_message_ids: set[int],
    user_id: int,
) -> None:
    """Close an open link prompt so its message does not stay above the list.

    Only the link step is closed. A threshold step, a confirmation and an
    ``EditAlert`` dialog stay. ``keep_message_ids`` are the messages the
    refresh itself is editing; those are never deleted.
    """
    if await state.get_state() != AddProduct.waiting_link.state:
        return
    data = await state.get_data()
    await state.clear()
    prompt_id = data.get(_KEY_PROMPT_MESSAGE_ID)
    if type(prompt_id) is not int or prompt_id in keep_message_ids:
        return
    bot = progress.bot
    if bot is None:
        return
    try:
        await bot.delete_message(chat_id=progress.chat.id, message_id=prompt_id)
    except TelegramAPIError as exc:
        logger.bind(user_id=user_id, error_type=type(exc).__name__).warning(
            "Could not delete the add-link prompt"
        )


async def _finish(callback: CallbackQuery, state: FSMContext, text: str) -> None:
    """Clear the dialog, then report the outcome through the single exit point."""
    await state.clear()
    await reply_to_callback(callback, text, reply_markup=main_menu_keyboard())


async def _confirmation_is_current(state: FSMContext, message_id: int) -> bool:
    if await state.get_state() != AddProduct.confirming.state:
        return False
    return (await state.get_data()).get(_KEY_CONFIRM_MESSAGE_ID) == message_id


async def _send_checking_notice(message: Message) -> Message | None:
    """Send the "checking" notice; a Bot API refusal must not break the step."""
    try:
        return await message.answer(texts.ADD_CHECKING_TEXT)
    except TelegramAPIError as exc:
        logger.bind(error_type=type(exc).__name__).warning(
            "Could not send the checking notice"
        )
        return None


async def _discard_if_stale(
    marker: int, notice: Message | None, state: FSMContext, user_id: int
) -> bool:
    """Report whether this link step was superseded; if so, drop its outcome.

    The step is current while the dialog still waits for a link and the
    FSM marker equals ``marker``. A stale step only retitles its notice.
    """
    reason = "state_changed"
    if await state.get_state() == AddProduct.waiting_link.state:
        data = await state.get_data()
        if data.get(_KEY_LINK_MESSAGE_ID) == marker:
            return False
        reason = "marker_mismatch"
    logger.bind(user_id=user_id, reason=reason).info(
        "Product check result dropped: the dialog moved on"
    )
    if notice is not None:
        try:
            await notice.edit_text(texts.ADD_CHECK_DROPPED_TEXT, parse_mode=None)
        except Exception as exc:
            logger.bind(error_type=type(exc).__name__).warning(
                "Could not retitle the dropped checking notice"
            )
    return True


class _Skip(Enum):
    """Why the tracked-product lookup produced no card."""

    no_match = "no_match"
    stale = "stale"


async def _lookup_tracked(
    marker: int,
    ref: ProductQuery,
    user_id: int,
    state: FSMContext,
    tracking: TrackingService,
    notice: Message | None = None,
) -> ProductCard | _Skip:
    """Find the caller's already tracked product for this link step.

    A card is returned only for a current step, with the dialog already
    cleared; a superseded step yields ``stale`` and changes nothing.
    """
    match ref:
        case BareArticle(article=article):
            card = await tracking.find_tracked_article(user_id, article)
        case ProductRef(marketplace=marketplace, article=article):
            kwargs = {"wb_size_id": ref.wb_size_id} if ref.wb_size_id else {}
            card = await tracking.find_tracked_product(
                user_id, marketplace, article, **kwargs
            )
        case OzonShortLink():
            # Nothing to look up before the code is expanded into a product.
            card = None
        case _:
            assert_never(ref)
    if card is None:
        return _Skip.no_match
    if await _discard_if_stale(marker, notice, state, user_id):
        return _Skip.stale
    await state.clear()
    return card


def _already_tracked_screen(
    card: ProductCard, display_timezone: ZoneInfo
) -> tuple[str, InlineKeyboardMarkup]:
    """Product card prefixed with the "already tracked" line."""
    text, keyboard = card_screen(card, display_timezone)
    return f"{texts.ADD_ALREADY_TRACKED_TEXT}\n\n{text}", keyboard


def _parse_fetched_at(raw: object) -> datetime | None:
    """Parse the draft's price timestamp; anything broken or naive is None."""
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if value.tzinfo is None:
        return None
    return value


def _draft_size(data: dict[str, Any]) -> tuple[int, str | None] | None:
    size_id = data.get(_KEY_WB_SIZE_ID, 0)
    size_name = data.get(_KEY_WB_SIZE_NAME)
    if (
        type(size_id) is not int
        or not 0 <= size_id <= MAX_ARTICLE
        or (
            size_name is not None
            and (not isinstance(size_name, str) or len(size_name) > 150)
        )
        or (size_id == 0 and size_name is not None)
        or (size_id > 0 and data.get(_KEY_MARKETPLACE) != Marketplace.wb.value)
    ):
        return None
    return size_id, size_name


def _draft_source(data: dict[str, Any]) -> int | _DraftSource:
    # A malformed explicit binding must never fall through to product creation.
    if _KEY_PRODUCT_ID in data:
        product_id = data[_KEY_PRODUCT_ID]
        if type(product_id) is int and 0 < product_id <= _MAX_PRODUCT_ID:
            return product_id
        return _DraftSource.stale
    link_message_id = data.get(_KEY_LINK_MESSAGE_ID)
    if type(link_message_id) is int and link_message_id > 0:
        return _DraftSource.link
    return _DraftSource.stale


async def enter_price_step(
    state: FSMContext,
    marketplace: Marketplace,
    article: int,
    name: str,
    price: int,
    *,
    price_fetched_at: datetime | None,
    wb_size_id: int = 0,
    wb_size_name: str | None = None,
    price_unknown: bool = False,
    product_id: int | None = None,
) -> None:
    """Move the dialog to the threshold step with the product draft in FSM.

    The timestamp key is always written (ISO string or None) so a previous
    draft's value never leaks into this product. `price_unknown` marks a
    product the marketplace currently has no price for: the direction cannot
    be derived from an amount, so the dialog asks for it explicitly (PAB-136).
    """
    draft = {
        _KEY_MARKETPLACE: marketplace.value,
        _KEY_ARTICLE: article,
        _KEY_NAME: name,
        _KEY_CURRENT_PRICE: price,
        _KEY_WB_SIZE_ID: wb_size_id,
        _KEY_WB_SIZE_NAME: wb_size_name,
        _KEY_PRICE_UNKNOWN: price_unknown,
        _KEY_DIRECTION: None,
        _KEY_PRICE_FETCHED_AT: (
            price_fetched_at.isoformat() if price_fetched_at is not None else None
        ),
    }
    if product_id is not None:
        draft[_KEY_PRODUCT_ID] = product_id
    await state.update_data(draft)
    await state.set_state(AddProduct.waiting_target_price)


async def _deliver_outcome(
    message: Message | InaccessibleMessage,
    notice: Message | None,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | Default | None = _BOT_DEFAULT_PARSE_MODE,
) -> None:
    """Show the step outcome by editing the notice, else as a new message.

    Only ``TelegramBadRequest`` (message gone or not editable) falls back to
    a new message; other errors propagate to the ``errors`` handler.
    """
    if notice is not None:
        try:
            await notice.edit_text(
                text, reply_markup=reply_markup, parse_mode=parse_mode
            )
        except TelegramBadRequest:
            pass
        else:
            return
    await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)


async def _preview(
    tracking: TrackingService, user_id: int, ref: ProductRef | BareArticle
) -> tuple[Marketplace, MarketplaceFetchResult]:
    """Preview a link or a bare article; return where the outcome came from."""
    match ref:
        case BareArticle(article=article):
            outcome = await tracking.preview_article(user_id, article)
            return outcome.marketplace, outcome.result
        case ProductRef(marketplace=marketplace, article=article):
            kwargs = {"wb_size_id": ref.wb_size_id} if ref.wb_size_id else {}
            return marketplace, await tracking.preview(
                user_id, marketplace, article, **kwargs
            )
        case _:
            assert_never(ref)


async def _expand_short_link(
    anchor: Message | InaccessibleMessage,
    marker: int,
    notice: Message | None,
    code: str,
    user_id: int,
    state: FSMContext,
    tracking: TrackingService,
    display_timezone: ZoneInfo,
) -> ProductRef | None:
    """Expand an Ozon short link; None means the outcome is already delivered.

    A product the caller already tracks is shown as its card (Р5); a refusal
    or a superseded step ends the check without a result.
    """
    try:
        outcome = await tracking.resolve_short_link(code)
    except MarketplaceNotSupportedError:
        if not await _discard_if_stale(marker, notice, state, user_id):
            await _deliver_outcome(
                anchor,
                notice,
                texts.ADD_MARKETPLACE_UNSUPPORTED_TEXT,
                reply_markup=cancel_keyboard(),
            )
        return None
    if await _discard_if_stale(marker, notice, state, user_id):
        return None
    match outcome:
        case ProductRef():
            found = await _lookup_tracked(
                marker, outcome, user_id, state, tracking, notice
            )
            if isinstance(found, ProductCard):
                text, keyboard = _already_tracked_screen(found, display_timezone)
                await _deliver_outcome(
                    anchor, notice, text, reply_markup=keyboard, parse_mode=None
                )
                return None
            if found is _Skip.stale:
                return None
            return outcome
        case MarketplaceFetchFailure():
            refusal = texts.short_link_failure_text(outcome.reason)
        case ShortLinkRefusal.not_a_product:
            refusal = texts.SHORT_LINK_UNRESOLVED_TEXT
        case _:
            assert_never(outcome)
    await _deliver_outcome(anchor, notice, refusal, reply_markup=cancel_keyboard())
    return None


async def _check_and_deliver(
    anchor: Message | InaccessibleMessage,
    marker: int,
    notice: Message | None,
    ref: ProductQuery,
    user_id: int,
    state: FSMContext,
    tracking: TrackingService,
    display_timezone: ZoneInfo,
) -> None:
    """Check the product and deliver the outcome of the link step.

    Shared by the link message and the "add this product" button. ``marker``
    is the id already stored in FSM; ``anchor`` takes a new message when the
    notice cannot be edited. An Ozon short link is expanded first.
    """
    target: ProductRef | BareArticle
    match ref:
        case OzonShortLink(code=code):
            expanded = await _expand_short_link(
                anchor, marker, notice, code, user_id, state, tracking, display_timezone
            )
            if expanded is None:
                return
            target = expanded
        case ProductRef() | BareArticle():
            target = ref
        case _:
            assert_never(ref)
    try:
        marketplace, result = await _preview(tracking, user_id, target)
    except ProductLimitExceededError as exc:
        if await _discard_if_stale(marker, notice, state, user_id):
            return
        await state.clear()
        await _deliver_outcome(
            anchor,
            notice,
            texts.limit_exceeded_text(exc.limit),
            reply_markup=main_menu_keyboard(),
        )
        return
    except MarketplaceNotSupportedError:
        if await _discard_if_stale(marker, notice, state, user_id):
            return
        await _deliver_outcome(
            anchor,
            notice,
            texts.ADD_MARKETPLACE_UNSUPPORTED_TEXT,
            reply_markup=cancel_keyboard(),
        )
        return
    fetched_at = datetime.now(UTC)
    if await _discard_if_stale(marker, notice, state, user_id):
        return
    if isinstance(result, MarketplaceFetchFailure):
        size_id = target.wb_size_id if isinstance(target, ProductRef) else 0
        if result.reason is FetchFailureReason.out_of_stock and result.product_name:
            # The product exists but has no price to track: offer tracking it
            # with an explicitly chosen direction (PAB-136).
            await enter_price_step(
                state,
                marketplace,
                target.article,
                result.product_name,
                0,
                price_fetched_at=None,
                wb_size_id=size_id,
                price_unknown=True,
            )
            await _deliver_outcome(
                anchor,
                notice,
                texts.product_unavailable_text(
                    marketplace, result.product_name, wb_size_id=size_id
                ),
                reply_markup=cancel_keyboard(),
                parse_mode=None,
            )
            return
        match target:
            case BareArticle():
                failure = texts.article_failure_text(marketplace, result.reason)
            case ProductRef():
                failure = _failure_text(result.reason)
            case _:
                assert_never(target)
        await _deliver_outcome(
            anchor,
            notice,
            failure,
            reply_markup=cancel_keyboard(),
        )
        return
    size_id = target.wb_size_id if isinstance(target, ProductRef) else 0
    size = result.wb_sizes.get(size_id) if size_id and result.wb_sizes else None
    size_name = size.name if size is not None else None
    # Accepted window: an interrupt landing between the check above and
    # these writes (a few Redis round-trips) can still be overwritten.
    await enter_price_step(
        state,
        marketplace,
        target.article,
        result.name,
        result.price,
        price_fetched_at=fetched_at,
        wb_size_id=size_id,
        wb_size_name=size_name,
    )
    await _deliver_outcome(
        anchor,
        notice,
        texts.product_found_text(
            marketplace,
            result.name,
            result.price,
            wb_size_id=size_id,
            wb_size_name=size_name,
            is_ozon_card_price=(
                result.is_ozon_card_price if marketplace is Marketplace.ozon else None
            ),
        ),
        reply_markup=cancel_keyboard(),
        parse_mode=None,
    )


async def _start_from_button(
    callback: CallbackQuery,
    ref: ProductQuery,
    state: FSMContext,
    tracking: TrackingService,
    display_timezone: ZoneInfo,
) -> None:
    """Restart the dialog at the link step with an already parsed reference."""
    message = callback.message
    if message is None:
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)
        return
    await state.clear()
    await state.set_state(AddProduct.waiting_link)
    await state.update_data({_KEY_LINK_MESSAGE_ID: message.message_id})
    found = await _lookup_tracked(
        message.message_id, ref, callback.from_user.id, state, tracking
    )
    if isinstance(found, ProductCard):
        text, keyboard = _already_tracked_screen(found, display_timezone)
        await edit_callback_message(
            callback,
            text,
            reply_markup=keyboard,
            alert_text=texts.ADD_STALE_ALERT_TEXT,
        )
        return
    if found is _Skip.stale:
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)
        return
    notice = await edit_callback_message(callback, texts.ADD_CHECKING_TEXT)
    await _check_and_deliver(
        message,
        message.message_id,
        notice,
        ref,
        callback.from_user.id,
        state,
        tracking,
        display_timezone,
    )


def create_router() -> Router:
    """Build a fresh ``add_product`` router (see ``common.create_router``)."""
    router = Router(name="add_product")
    middleware = TrackingServiceMiddleware()
    router.message.middleware(middleware)
    router.callback_query.middleware(middleware)

    @router.message(Command("add"))
    async def cmd_add(message: Message, state: FSMContext) -> None:
        """Start the dialog (restarts it if one is already running)."""
        await state.clear()
        await state.set_state(AddProduct.waiting_link)
        sent = await message.answer(
            texts.ADD_PROMPT_LINK_TEXT, reply_markup=cancel_keyboard()
        )
        await state.update_data({_KEY_PROMPT_MESSAGE_ID: sent.message_id})

    @router.callback_query(F.data == CB_MENU_ADD)
    async def on_menu_add(callback: CallbackQuery, state: FSMContext) -> None:
        """ "Add a product" button: same effect as /add, edited in place."""
        await state.clear()
        await state.set_state(AddProduct.waiting_link)
        shown = await edit_callback_message(
            callback,
            texts.ADD_PROMPT_LINK_TEXT,
            reply_markup=cancel_keyboard(),
            alert_text=texts.MENU_STALE_ALERT_TEXT,
        )
        if shown is not None:
            await state.update_data({_KEY_PROMPT_MESSAGE_ID: shown.message_id})

    @router.callback_query(AddRefCb.filter())
    async def on_add_ref(
        callback: CallbackQuery,
        callback_data: AddRefCb,
        state: FSMContext,
        tracking: TrackingService,
        display_timezone: ZoneInfo,
    ) -> None:
        """ "Add this product" button: restart the dialog at the link step."""
        ref = ProductRef(
            marketplace=callback_data.marketplace, article=callback_data.article
        )
        await _start_from_button(callback, ref, state, tracking, display_timezone)

    @router.callback_query(AddArticleCb.filter())
    async def on_add_article(
        callback: CallbackQuery,
        callback_data: AddArticleCb,
        state: FSMContext,
        tracking: TrackingService,
        display_timezone: ZoneInfo,
    ) -> None:
        """ "Add this product" button under a bare article offer."""
        ref = BareArticle(callback_data.article)
        await _start_from_button(callback, ref, state, tracking, display_timezone)

    @router.callback_query(AddWbSizeCb.filter())
    async def on_add_wb_size(
        callback: CallbackQuery,
        callback_data: AddWbSizeCb,
        state: FSMContext,
        tracking: TrackingService,
        display_timezone: ZoneInfo,
    ) -> None:
        ref = ProductRef(
            Marketplace.wb, callback_data.article, callback_data.wb_size_id
        )
        await _start_from_button(callback, ref, state, tracking, display_timezone)

    @router.callback_query(AddShortLinkCb.filter())
    async def on_add_short_link(
        callback: CallbackQuery,
        callback_data: AddShortLinkCb,
        state: FSMContext,
        tracking: TrackingService,
        display_timezone: ZoneInfo,
    ) -> None:
        """ "Add this product" button under a short-link offer."""
        try:
            ref = ozon_short_link(callback_data.code)
        except ProductRefParseError:
            await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)
            return
        await _start_from_button(callback, ref, state, tracking, display_timezone)

    @router.callback_query(F.data.startswith(AddShortLinkCb.__prefix__))
    async def on_stale_add_short_link(callback: CallbackQuery) -> None:
        """Forged or malformed payload: never touch the service."""
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)

    @router.callback_query(F.data.startswith(AddWbSizeCb.__prefix__))
    async def on_stale_add_wb_size(callback: CallbackQuery) -> None:
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)

    @router.callback_query(F.data.startswith(AddArticleCb.__prefix__))
    async def on_stale_add_article(callback: CallbackQuery) -> None:
        """Forged or malformed payload: never touch the service."""
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)

    @router.callback_query(F.data.startswith(AddRefCb.__prefix__))
    async def on_stale_add_ref(callback: CallbackQuery) -> None:
        """Forged or malformed payload: never touch the service."""
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)

    @router.message(StateFilter(AddProduct.waiting_link), F.text)
    async def on_link(
        message: Message,
        state: FSMContext,
        tracking: TrackingService,
        display_timezone: ZoneInfo,
    ) -> None:
        """Parse the link, show the product card or an honest refusal."""
        if message.from_user is None or message.text is None:
            return
        raw = message.text[:MAX_TEXT_LENGTH]
        try:
            ref = extract_product_ref(raw)
        except MultipleProductRefsError:
            await message.answer(
                texts.MULTIPLE_PRODUCT_REFS_TEXT, reply_markup=cancel_keyboard()
            )
            return
        except ProductRefParseError:
            await message.answer(
                texts.ADD_LINK_FORMAT_HINT_TEXT, reply_markup=cancel_keyboard()
            )
            return
        # Window accepted: RedisStorage.update_data reads and writes in separate steps.
        await state.update_data({_KEY_LINK_MESSAGE_ID: message.message_id})
        found = await _lookup_tracked(
            message.message_id, ref, message.from_user.id, state, tracking
        )
        if isinstance(found, ProductCard):
            text, keyboard = _already_tracked_screen(found, display_timezone)
            await message.answer(text, reply_markup=keyboard, parse_mode=None)
            return
        if found is _Skip.stale:
            return
        notice = await _send_checking_notice(message)
        await _check_and_deliver(
            message,
            message.message_id,
            notice,
            ref,
            message.from_user.id,
            state,
            tracking,
            display_timezone,
        )

    @router.message(StateFilter(AddProduct.waiting_target_price), F.text)
    async def on_target_price(message: Message, state: FSMContext) -> None:
        """Convert rubles to kopecks and show the confirmation step."""
        if message.text is None:
            return
        data = await state.get_data()
        if _draft_source(data) is _DraftSource.stale:
            await state.clear()
            await message.answer(
                texts.ADD_STALE_TEXT, reply_markup=main_menu_keyboard()
            )
            return
        try:
            target_price = rubles_to_kopecks(message.text[:MAX_TEXT_LENGTH])
        except InvalidPriceInputError:
            await message.answer(
                texts.ADD_PRICE_INVALID_TEXT, reply_markup=cancel_keyboard()
            )
            return
        name = data.get(_KEY_NAME)
        current_price = data.get(_KEY_CURRENT_PRICE)
        size = _draft_size(data)
        if (
            not isinstance(name, str)
            or not isinstance(current_price, int)
            or size is None
        ):
            await state.clear()
            await message.answer(
                texts.ADD_STALE_TEXT, reply_markup=main_menu_keyboard()
            )
            return
        if data.get(_KEY_PRICE_UNKNOWN) is True:
            await state.update_data({_KEY_TARGET_PRICE: target_price})
            await state.set_state(AddProduct.waiting_direction)
            await message.answer(
                texts.ADD_DIRECTION_PROMPT_TEXT,
                reply_markup=direction_keyboard(),
            )
            return
        try:
            direction = choose_direction(current_price, target_price)
        except TargetEqualsCurrentPriceError:
            await message.answer(
                texts.ADD_TARGET_EQUALS_TEXT, reply_markup=cancel_keyboard()
            )
            return
        await state.update_data({_KEY_TARGET_PRICE: target_price})
        await state.set_state(AddProduct.confirming)
        card = await message.answer(
            texts.confirm_text(
                name,
                current_price,
                target_price,
                direction,
                wb_size_id=size[0],
                wb_size_name=size[1],
            ),
            reply_markup=confirm_keyboard(),
            parse_mode=None,
        )
        await state.update_data({_KEY_CONFIRM_MESSAGE_ID: card.message_id})

    @router.message(
        StateFilter(AddProduct.waiting_link, AddProduct.waiting_target_price),
        ~F.text,
    )
    async def on_not_text(message: Message) -> None:
        """Non-text input on a text step: explain, keep the state."""
        await message.answer(texts.ADD_NOT_TEXT_TEXT, reply_markup=cancel_keyboard())

    @router.callback_query(
        StateFilter(AddProduct.waiting_direction), AddDirectionCb.filter()
    )
    async def on_direction(
        callback: CallbackQuery, callback_data: AddDirectionCb, state: FSMContext
    ) -> None:
        """Store the direction chosen for a product without a price, then confirm.

        The direction is user input: the dialog cannot derive it from an amount
        when no price is known (PAB-136).
        """
        data = await state.get_data()
        name = data.get(_KEY_NAME)
        target_price = data.get(_KEY_TARGET_PRICE)
        size = _draft_size(data)
        if (
            _draft_source(data) is _DraftSource.stale
            or data.get(_KEY_PRICE_UNKNOWN) is not True
            or not isinstance(name, str)
            or not isinstance(target_price, int)
            or size is None
        ):
            await _finish(callback, state, texts.ADD_STALE_TEXT)
            return
        await state.update_data({_KEY_DIRECTION: callback_data.direction.value})
        await state.set_state(AddProduct.confirming)
        shown = await edit_callback_message(
            callback,
            texts.confirm_text(
                name,
                0,
                target_price,
                callback_data.direction,
                wb_size_id=size[0],
                wb_size_name=size[1],
                price_unknown=True,
            ),
            reply_markup=confirm_keyboard(),
            alert_text=texts.ADD_STALE_ALERT_TEXT,
        )
        # A message-less callback cannot reach a state-filtered handler: the FSM
        # chat identity comes from the pressed message, so `shown` is a message.
        assert shown is not None
        await state.update_data({_KEY_CONFIRM_MESSAGE_ID: shown.message_id})

    @router.callback_query(F.data.startswith(AddDirectionCb.__prefix__))
    async def on_stale_add_direction(callback: CallbackQuery) -> None:
        """Forged or out-of-order direction payload: never touch the service."""
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)

    @router.message(StateFilter(AddProduct.waiting_direction))
    async def on_direction_input(message: Message) -> None:
        """Only the buttons pick a direction: keep the step and re-prompt."""
        await message.answer(
            texts.ADD_DIRECTION_PROMPT_TEXT, reply_markup=direction_keyboard()
        )

    @router.message(StateFilter(AddProduct.confirming))
    async def on_text_while_confirming(message: Message, state: FSMContext) -> None:
        """Text instead of a button press: point at the buttons, keep the state.

        The hint carries a fresh "Confirm" button, so it becomes the only
        live card; the previous one turns stale.
        """
        hint = await message.answer(
            texts.ADD_CONFIRM_HINT_TEXT, reply_markup=confirm_keyboard()
        )
        await state.update_data({_KEY_CONFIRM_MESSAGE_ID: hint.message_id})

    @router.callback_query(StateFilter(EditAlert), F.data == CB_ADD_CANCEL)
    async def on_stale_cancel(callback: CallbackQuery) -> None:
        """Old "Cancel" of the /add dialog must not end a threshold edit."""
        await callback.answer(texts.LIST_STALE_BUTTON_ALERT_TEXT, show_alert=True)

    @router.callback_query(F.data == CB_ADD_CANCEL)
    async def on_cancel(callback: CallbackQuery, state: FSMContext) -> None:
        """Cancel from any step; clearing an empty state is harmless."""
        await _finish(callback, state, texts.CANCEL_TEXT)

    @router.callback_query(StateFilter(AddProduct.confirming), F.data == CB_ADD_CONFIRM)
    async def on_confirm(
        callback: CallbackQuery, state: FSMContext, tracking: TrackingService
    ) -> None:
        """Confirm the draft's operation for the pressing user only."""
        data = await state.get_data()
        if (
            not isinstance(callback.message, Message)
            or data.get(_KEY_CONFIRM_MESSAGE_ID) != callback.message.message_id
        ):
            await callback.answer(texts.ADD_OLD_CARD_ALERT_TEXT, show_alert=True)
            return
        source = _draft_source(data)
        if source is _DraftSource.stale:
            await _finish(callback, state, texts.ADD_STALE_TEXT)
            return
        try:
            marketplace = Marketplace(data[_KEY_MARKETPLACE])
            article = data[_KEY_ARTICLE]
            name = data[_KEY_NAME]
            current_price = data[_KEY_CURRENT_PRICE]
            target_price = data[_KEY_TARGET_PRICE]
        except KeyError, ValueError:
            await _finish(callback, state, texts.ADD_STALE_TEXT)
            return
        size = _draft_size(data)
        if (
            not isinstance(article, int)
            or not isinstance(name, str)
            or not isinstance(current_price, int)
            or not isinstance(target_price, int)
            or size is None
        ):
            await _finish(callback, state, texts.ADD_STALE_TEXT)
            return
        price_unknown = data.get(_KEY_PRICE_UNKNOWN) is True
        direction_kwargs: dict[str, AlertDirection] = {}
        if price_unknown:
            raw_direction = data.get(_KEY_DIRECTION)
            if not isinstance(raw_direction, str):
                await _finish(callback, state, texts.ADD_STALE_TEXT)
                return
            try:
                direction_kwargs["direction"] = AlertDirection(raw_direction)
            except ValueError:
                await _finish(callback, state, texts.ADD_STALE_TEXT)
                return
        try:
            if isinstance(source, int):
                direction = direction_kwargs.get("direction") or choose_direction(
                    current_price, target_price
                )
                alert = await tracking.add_alert_to_existing_product(
                    callback.from_user.id, source, target_price, direction=direction
                )
            else:
                size_kwargs: _SizeKwargs = (
                    {"wb_size_id": size[0], "wb_size_name": size[1]} if size[0] else {}
                )
                alert = await tracking.add_tracking(
                    callback.from_user.id,
                    marketplace,
                    article,
                    name,
                    current_price,
                    target_price,
                    price_fetched_at=_parse_fetched_at(data.get(_KEY_PRICE_FETCHED_AT)),
                    **size_kwargs,
                    **direction_kwargs,
                )
        except ProductLimitExceededError as exc:
            if not await _confirmation_is_current(state, callback.message.message_id):
                await callback.answer()
                return
            await _finish(callback, state, texts.limit_exceeded_text(exc.limit))
        except DuplicateAlertError:
            # A second tap loses the write after the first tap has already
            # cleared this dialog. Reopening the price step would cover the
            # success message and treat the next text as a new amount.
            if not await _confirmation_is_current(state, callback.message.message_id):
                await callback.answer()
                return
            await state.set_state(AddProduct.waiting_target_price)
            await edit_callback_message(
                callback,
                texts.ALERT_DUPLICATE_TEXT,
                reply_markup=duplicate_exit_keyboard(),
                alert_text=texts.ALERT_DUPLICATE_TEXT,
            )
        except MarketplaceNotSupportedError:
            if not await _confirmation_is_current(state, callback.message.message_id):
                await callback.answer()
                return
            await _finish(callback, state, texts.ADD_MARKETPLACE_UNSUPPORTED_TEXT)
        except TargetEqualsCurrentPriceError:
            if not await _confirmation_is_current(state, callback.message.message_id):
                await callback.answer()
                return
            await _finish(callback, state, texts.ADD_TARGET_EQUALS_RESTART_TEXT)
        else:
            current = await _confirmation_is_current(state, callback.message.message_id)
            if alert is None:
                if current:
                    await _finish(callback, state, texts.PRODUCT_ALREADY_GONE_TEXT)
                else:
                    await callback.answer()
                return
            text = texts.added_text(
                name,
                target_price,
                alert.direction,
                wb_size_id=size[0],
                wb_size_name=size[1],
                price_unknown=price_unknown,
            )
            if current:
                await _finish(callback, state, text)
            else:
                await reply_to_callback(callback, text)

    @router.callback_query(F.data == CB_ADD_CONFIRM)
    async def on_stale_confirm(callback: CallbackQuery) -> None:
        """Confirm pressed outside the confirmation step: never touch the service."""
        await callback.answer(texts.ADD_STALE_ALERT_TEXT, show_alert=True)

    return router
