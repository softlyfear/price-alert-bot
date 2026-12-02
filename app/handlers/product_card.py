"""Product card screen shared by the /list and /add routers.

Lives in its own module so that both routers can import it without an
import cycle.
"""

from datetime import UTC
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardMarkup

from app.bot import texts
from app.bot.keyboards import product_card_keyboard
from app.domain.links import build_product_url
from app.services.tracking import ProductCard


def card_screen(
    card: ProductCard, display_timezone: ZoneInfo
) -> tuple[str, InlineKeyboardMarkup]:
    """Text and keyboard of the product card screen."""
    product = card.product
    fetched_at = product.price_fetched_at
    price_label = (
        texts.price_time_label(fetched_at, datetime.now(UTC), display_timezone)
        if fetched_at is not None
        else None
    )
    initial_line = (
        texts.initial_price_text(
            product.initial_price,
            product.current_price,
            texts.added_date_label(
                product.created_at, datetime.now(UTC), display_timezone
            ),
        )
        if product.initial_price is not None
        else None
    )
    text = texts.product_card_text(
        product.product_name,
        product.marketplace,
        build_product_url(
            product.marketplace, product.article, wb_size_id=product.wb_size_id
        ),
        product.current_price,
        [(alert.direction, alert.target_price) for alert in card.alerts],
        price_label,
        initial_line=initial_line,
        wb_size_id=product.wb_size_id,
        wb_size_name=product.wb_size_name,
        last_failure=product.last_failure,
        manually_out_of_stock=product.manual_out_of_stock_at is not None,
    )
    return text, product_card_keyboard(
        product.id,
        card.alerts,
        card.list_page,
        manual_out_of_stock_at=product.manual_out_of_stock_at,
    )
