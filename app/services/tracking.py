"""Tracking service: preview a product and start tracking its price."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from enum import StrEnum
from urllib.parse import urlsplit

import httpx
from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.domain.exceptions import DuplicateAlertError
from app.domain.exceptions import MarketplaceNotSupportedError
from app.domain.exceptions import ProductLimitExceededError
from app.domain.exceptions import ProductRefParseError
from app.domain.links import BARE_ARTICLE_MARKETPLACES
from app.domain.links import ProductRef
from app.domain.links import parse_ozon_product_location
from app.domain.thresholds import choose_direction
from app.models.alert import Alert
from app.models.enums import AlertDirection
from app.models.enums import Marketplace
from app.models.enums import ProductFailure
from app.models.product import Product
from app.models.user import User
from app.repositories.alert import AlertRepository
from app.repositories.product import ProductRepository
from app.repositories.user import UserRepository
from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.schemas.marketplace import MarketplaceFetchResult
from app.services.base_client import BaseMarketplaceClient
from app.services.client_factory import UnsupportedMarketplaceError
from app.services.failure_levels import failure_log_level
from app.services.price_service import select_wb_size

LIST_PAGE_SIZE = 10
"""Products per page of the "My products" list (PROJECT.md 2.13 R20)."""

LOCATION_HOST_MAX_CHARS = 255
"""Log-bound width of a `Location` host recorded in a log record."""


@dataclass(frozen=True, slots=True)
class ProductCard:
    """A product with its alerts (sorted by `target_price`) and its list page."""

    product: Product
    alerts: tuple[Alert, ...]
    list_page: int


@dataclass(frozen=True, slots=True)
class ProductPage:
    """One page of the caller's products; `page` is already clamped."""

    products: tuple[Product, ...]
    total: int
    page: int
    pages: int


@dataclass(frozen=True, slots=True)
class ArticlePreview:
    """Outcome of a bare-article preview and the marketplace it came from."""

    marketplace: Marketplace
    result: MarketplaceFetchResult


class ShortLinkRefusal(StrEnum):
    """Why an expanded short link was refused (not a marketplace failure)."""

    not_a_product = "not_a_product"


class AlertRemoval(StrEnum):
    """Outcome of removing a single alert."""

    not_found = "not_found"
    removed = "removed"
    removed_with_product = "removed_with_product"


class AlertChange(StrEnum):
    """Outcome of changing the threshold of a single alert."""

    changed = "changed"
    unchanged = "unchanged"
    not_found = "not_found"


def _location_host(location: str) -> str:
    """Host of a `Location` for the log (no path, no query); empty if unparsable."""
    try:
        return (urlsplit(location).hostname or "")[:LOCATION_HOST_MAX_CHARS]
    except ValueError:
        return ""


class TrackingService:
    """Orchestrates adding a product to tracking and managing the list.

    Does not commit or roll back: the transaction belongs to the caller
    (bot middleware). Duplicates are resolved with a SAVEPOINT per insert.
    """

    def __init__(
        self,
        session: AsyncSession,
        http_client: httpx.AsyncClient,
        client_factory: Callable[
            [Marketplace, httpx.AsyncClient], BaseMarketplaceClient
        ],
        max_products_per_user: int,
    ) -> None:
        self._session = session
        self._http_client = http_client
        self._client_factory = client_factory
        self._max_products = max_products_per_user
        self._users = UserRepository(session)
        self._products = ProductRepository(session)
        self._alerts = AlertRepository(session)

    async def preview(
        self,
        tg_user_id: int,
        marketplace: Marketplace,
        article: int,
        *,
        wb_size_id: int = 0,
    ) -> MarketplaceFetchResult:
        """Fetch current product data for the dialog; failures are values."""
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is not None:
            await self._ensure_within_limit(user, marketplace, article, wb_size_id)
        result = await self._fetch(marketplace, article, routes_on_not_found=False)
        return select_wb_size(result, wb_size_id)

    async def resolve_short_link(
        self, code: str
    ) -> ProductRef | MarketplaceFetchFailure | ShortLinkRefusal:
        """Expand an Ozon short link into a `ProductRef`; failures are values.

        `code` must already pass `ozon_short_link`. No database access. Neither
        the code nor the `Location` query is logged, only the `Location` host.
        """
        client = self._client_for(Marketplace.ozon)
        outcome = await client.resolve_short_link(code)
        if isinstance(outcome, MarketplaceFetchFailure):
            logger.bind(
                reason=str(outcome.reason), marketplace=str(Marketplace.ozon)
            ).log(failure_log_level(outcome.reason), "Short link expansion failed")
            return outcome
        try:
            return parse_ozon_product_location(outcome)
        except ProductRefParseError:
            logger.bind(location_host=_location_host(outcome)).warning(
                "Short link does not lead to an Ozon product"
            )
            return ShortLinkRefusal.not_a_product

    def _client_for(self, marketplace: Marketplace) -> BaseMarketplaceClient:
        try:
            return self._client_factory(marketplace, self._http_client)
        except UnsupportedMarketplaceError as exc:
            raise MarketplaceNotSupportedError(str(marketplace)) from exc

    async def preview_article(self, tg_user_id: int, article: int) -> ArticlePreview:
        """Preview a bare article: Wildberries first, Ozon only on `not_found`.

        Any other Wildberries failure is returned as is and Ozon is not asked:
        the same number could be a different product there (PROJECT.md 2.15
        R21). The limit is checked before the first network request.
        """
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is not None:
            await self._ensure_within_limit_any(
                user, BARE_ARTICLE_MARKETPLACES, article
            )
        *leading, last = BARE_ARTICLE_MARKETPLACES
        for marketplace in leading:
            result = await self._fetch(marketplace, article, routes_on_not_found=True)
            if (
                isinstance(result, MarketplaceFetchFailure)
                and result.reason is FetchFailureReason.not_found
            ):
                logger.bind(
                    reason=str(result.reason),
                    marketplace=str(marketplace),
                    article=article,
                ).info("Bare article not found, trying the next marketplace")
                continue
            return ArticlePreview(marketplace, result)
        return ArticlePreview(
            last, await self._fetch(last, article, routes_on_not_found=False)
        )

    async def _fetch(
        self, marketplace: Marketplace, article: int, *, routes_on_not_found: bool
    ) -> MarketplaceFetchResult:
        """Fetch and log a failure; a routed `not_found` is logged by the caller."""
        client = self._client_for(marketplace)
        result = await client.get_product_data(article)
        if isinstance(result, MarketplaceFetchFailure) and not (
            routes_on_not_found and result.reason is FetchFailureReason.not_found
        ):
            logger.bind(
                reason=str(result.reason),
                marketplace=str(marketplace),
                article=article,
            ).log(failure_log_level(result.reason), "Marketplace fetch failed")
        return result

    async def add_tracking(
        self,
        tg_user_id: int,
        marketplace: Marketplace,
        article: int,
        product_name: str,
        current_price: int,
        target_price: int,
        *,
        price_fetched_at: datetime | None,
        direction: AlertDirection | None = None,
        wb_size_id: int = 0,
        wb_size_name: str | None = None,
    ) -> Alert:
        """Create (or reuse) the product and add an alert for it.

        Without an explicit `direction` it follows from the threshold versus
        `current_price`; an equal threshold raises
        `TargetEqualsCurrentPriceError` before any database access. A product
        with no price to track (`current_price == 0`, PAB-136) has no such
        comparison, so the caller passes the direction the user chose; such a
        row is stored without an initial price and with an `out_of_stock`
        status until the first successful check. `price_fetched_at` is the
        moment the price was fetched (the dialog's `preview`); it is stored
        only for a new product.
        """
        chosen = (
            direction
            if direction is not None
            else choose_direction(current_price, target_price)
        )
        user, _ = await self._users.get_or_create_by_tg_id(tg_user_id)
        await self._ensure_within_limit(user, marketplace, article, wb_size_id)

        product = await self._get_by_identity(article, user.id, marketplace, wb_size_id)
        if product is None:
            product = await self._create_product(
                user.id,
                marketplace,
                article,
                product_name,
                current_price,
                price_fetched_at,
                wb_size_id,
                wb_size_name,
                no_price=direction is not None and current_price == 0,
            )
        return await self._create_alert(user.id, product.id, target_price, chosen)

    async def add_alert_to_existing_product(
        self,
        tg_user_id: int,
        product_id: int,
        target_price: int,
        *,
        direction: AlertDirection,
    ) -> Alert | None:
        """Add only to the selected row, keeping the confirmed direction.

        Return None for a missing user or a missing/foreign product. Raise
        ProductLimitExceededError or DuplicateAlertError on write refusal.
        Use a fresh session or an existing write transaction. The caller
        owns commit and rollback.
        """
        await self._products.begin_write()
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return None
        product = await self._products.get_by_id_for_user(product_id, user.id)
        if product is None:
            return None
        limit = await self._reached_product_limit(user)
        if limit is not None and not await self._has_active_alerts(user.id, product.id):
            raise ProductLimitExceededError(limit)
        return await self._create_alert(user.id, product.id, target_price, direction)

    async def product_limit(self, tg_user_id: int) -> int:
        """Return the caller's effective product limit, creating the user row.

        Help is the first read of the limit. The row has to exist then, so an
        operator can set ``product_limit`` before the user adds a product.
        A new row has no personal limit and therefore uses the global one.
        """
        user, _ = await self._users.get_or_create_by_tg_id(tg_user_id)
        return self._effective_limit(user)

    async def list_page(self, tg_user_id: int, page: int) -> ProductPage:
        """Return one page of the caller's products ordered by `id`.

        `page` is user input: it is clamped to `[1, pages]`. The number of
        queries is constant and does not depend on the number of products.
        """
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return ProductPage(products=(), total=0, page=1, pages=1)
        total = await self._products.count_by_user(user.id)
        pages = self._page_count(total)
        page = min(max(page, 1), pages)
        products = await self._products.get_page_by_user(
            user.id, LIST_PAGE_SIZE, (page - 1) * LIST_PAGE_SIZE
        )
        return ProductPage(
            products=tuple(products), total=total, page=page, pages=pages
        )

    async def list_page_of(self, tg_user_id: int, product_id: int) -> int:
        """Return the list page holding `product_id`, clamped to `[1, pages]`.

        Valid for an already deleted product: the page is computed from the
        number of the caller's products with a lower `id`.
        """
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return 1
        total = await self._products.count_by_user(user.id)
        before = await self._products.count_before(user.id, product_id)
        return min(before // LIST_PAGE_SIZE + 1, self._page_count(total))

    @staticmethod
    def _page_count(total: int) -> int:
        return max(1, -(-total // LIST_PAGE_SIZE))

    async def get_product_card(
        self, tg_user_id: int, product_id: int
    ) -> ProductCard | None:
        """Return the caller's product with its alerts, or None.

        A foreign and a missing `product_id` are indistinguishable.
        """
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return None
        product = await self._products.get_by_id_for_user(product_id, user.id)
        if product is None:
            return None
        return await self._build_card(user.id, product)

    async def mark_product_out_of_stock(
        self, tg_user_id: int, product_id: int
    ) -> ProductCard | None:
        """Set a personal mark once and return the caller's current card."""
        return await self._change_stock_mark(tg_user_id, product_id, marked_at=None)

    async def clear_product_out_of_stock(
        self, tg_user_id: int, product_id: int, *, marked_at: datetime
    ) -> ProductCard | None:
        """Clear only the mark identified by the card's exact UTC timestamp."""
        return await self._change_stock_mark(
            tg_user_id, product_id, marked_at=marked_at
        )

    async def _change_stock_mark(
        self, tg_user_id: int, product_id: int, *, marked_at: datetime | None
    ) -> ProductCard | None:
        await self._products.begin_write()
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return None
        product = await self._products.get_by_id_for_user(product_id, user.id)
        if product is None:
            return None
        if product.manual_out_of_stock_at == marked_at:
            product.manual_out_of_stock_at = (
                datetime.now(UTC) if marked_at is None else None
            )
            # Keep the existing audit timestamp instead of invoking its onupdate.
            flag_modified(product, "updated_at")
        return await self._build_card(user.id, product)

    async def find_tracked_product(
        self,
        tg_user_id: int,
        marketplace: Marketplace,
        article: int,
        *,
        wb_size_id: int = 0,
    ) -> ProductCard | None:
        """Return the caller's product by (marketplace, article), or None.

        Reads the database only: no marketplace request or writes.
        """
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return None
        product = await self._get_by_identity(article, user.id, marketplace, wb_size_id)
        if product is None:
            return None
        return await self._build_card(user.id, product)

    async def find_tracked_article(
        self, tg_user_id: int, article: int
    ) -> ProductCard | None:
        """Return the caller's product by a bare article, or None.

        Candidates follow `BARE_ARTICLE_MARKETPLACES`; the first tracked one
        wins. Reads the database only.
        """
        user = await self._users.get_by_tg_id(tg_user_id)
        if user is None:
            return None
        for marketplace in BARE_ARTICLE_MARKETPLACES:
            product = await self._products.get_by_article_and_user(
                article, user.id, marketplace
            )
            if product is not None:
                return await self._build_card(user.id, product)
        return None

    async def _build_card(self, user_id: int, product: Product) -> ProductCard:
        alerts = await self._alerts.get_by_user_and_product(user_id, product.id)
        before = await self._products.count_before(user_id, product.id)
        return ProductCard(
            product=product,
            alerts=tuple(sorted(alerts, key=lambda alert: alert.target_price)),
            list_page=before // LIST_PAGE_SIZE + 1,
        )

    async def remove_product(self, tg_user_id: int, product_id: int) -> bool:
        """Delete the caller's product; its alerts go with it (DB cascade)."""
        user, _ = await self._users.get_or_create_by_tg_id(tg_user_id)
        return await self._products.delete_for_user(product_id, user.id)

    async def remove_alert(self, tg_user_id: int, alert_id: int) -> AlertRemoval:
        """Delete the caller's alert; drop the product with its last alert.

        Runs in the caller's transaction, so the alert and product removal
        commit or roll back together.
        """
        user, _ = await self._users.get_or_create_by_tg_id(tg_user_id)
        alert = await self._alerts.get_by_id_for_user(alert_id, user.id)
        if alert is None:
            return AlertRemoval.not_found
        product_id = alert.product_id
        if not await self._alerts.delete_for_user(alert_id, user.id):
            return AlertRemoval.not_found
        remaining = await self._alerts.get_by_user_and_product(user.id, product_id)
        if remaining:
            return AlertRemoval.removed
        await self._products.delete_for_user(product_id, user.id)
        return AlertRemoval.removed_with_product

    async def change_alert_target(
        self, tg_user_id: int, alert_id: int, target_price: int
    ) -> AlertChange:
        """Change the caller's alert threshold; direction follows the price.

        Raises `TargetEqualsCurrentPriceError` for a threshold equal to the
        product's current price and `DuplicateAlertError` when another alert
        of the product already has the same (target, direction). The same
        (target, direction) as the alert's own is `unchanged`: nothing is
        written and `triggered_at` (cooldown) stays. When the product has no
        known price (`current_price == 0`, PAB-136) the alert keeps its own
        direction, because there is no price to compare against. Runs in the
        caller's transaction; the write is wrapped in a SAVEPOINT.
        """
        user, _ = await self._users.get_or_create_by_tg_id(tg_user_id)
        alert = await self._alerts.get_by_id_for_user(alert_id, user.id)
        if alert is None:
            return AlertChange.not_found
        product = await self._products.get_by_id_for_user(alert.product_id, user.id)
        if product is None:
            return AlertChange.not_found
        if product.current_price > 0:
            direction = choose_direction(product.current_price, target_price)
        else:
            # No price is known (PAB-136), so the comparison has nothing to
            # compare: keep the direction the user chose when adding the alert
            # instead of silently flipping it to `above`.
            direction = alert.direction
        if alert.direction is direction and alert.target_price == target_price:
            return AlertChange.unchanged
        if await self._find_duplicate(
            user.id, product.id, target_price, direction, exclude_alert_id=alert.id
        ):
            raise DuplicateAlertError
        try:
            async with self._session.begin_nested():
                updated = await self._alerts.update_target_for_user(
                    alert_id, user.id, target_price, direction
                )
        except IntegrityError as exc:
            if await self._find_duplicate(
                user.id, product.id, target_price, direction, exclude_alert_id=alert.id
            ):
                raise DuplicateAlertError from exc
            raise
        return AlertChange.changed if updated else AlertChange.not_found

    def _effective_limit(self, user: User) -> int:
        """Personal limit when set (`is not None`), else the global default."""
        return self._max_products if user.product_limit is None else user.product_limit

    async def _reached_product_limit(self, user: User) -> int | None:
        limit = self._effective_limit(user)
        active_products = await self._products.count_active_by_user(user.id)
        return limit if active_products >= limit else None

    async def _has_active_alerts(self, user_id: int, product_id: int) -> bool:
        alerts = await self._alerts.get_by_user_and_product(user_id, product_id)
        return any(alert.is_active for alert in alerts)

    async def _ensure_within_limit(
        self, user: User, marketplace: Marketplace, article: int, wb_size_id: int = 0
    ) -> None:
        """Raise when at the limit, unless the product is already counted."""
        await self._ensure_within_limit_any(user, (marketplace,), article, wb_size_id)

    async def _ensure_within_limit_any(
        self,
        user: User,
        marketplaces: tuple[Marketplace, ...],
        article: int,
        wb_size_id: int = 0,
    ) -> None:
        """Raise when at the limit, unless a candidate is already counted."""
        limit = await self._reached_product_limit(user)
        if limit is None:
            return
        for marketplace in marketplaces:
            product = await self._get_by_identity(
                article, user.id, marketplace, wb_size_id
            )
            if product is not None and await self._has_active_alerts(
                user.id, product.id
            ):
                return
        raise ProductLimitExceededError(limit)

    async def _get_by_identity(
        self, article: int, user_id: int, marketplace: Marketplace, wb_size_id: int
    ) -> Product | None:
        if wb_size_id:
            return await self._products.get_by_article_and_user(
                article, user_id, marketplace, wb_size_id=wb_size_id
            )
        return await self._products.get_by_article_and_user(
            article, user_id, marketplace
        )

    async def _create_product(
        self,
        user_id: int,
        marketplace: Marketplace,
        article: int,
        product_name: str,
        current_price: int,
        price_fetched_at: datetime | None,
        wb_size_id: int,
        wb_size_name: str | None,
        *,
        no_price: bool = False,
    ) -> Product:
        """Insert a product row; `no_price` marks "added without a price".

        The flag is explicit, not derived from `current_price == 0`: the
        inference path keeps its old shape (PAB-136). Such a row has no price,
        no initial price, no freshness stamp and a persisted `out_of_stock`
        status until the first success, because there is nothing honest to
        record yet.
        """
        try:
            async with self._session.begin_nested():
                return await self._products.create(
                    {
                        "user_id": user_id,
                        "marketplace": marketplace,
                        "article": article,
                        **(
                            {"wb_size_id": wb_size_id, "wb_size_name": wb_size_name}
                            if wb_size_id
                            else {}
                        ),
                        "product_name": product_name,
                        "current_price": current_price,
                        "initial_price": None if no_price else current_price,
                        "price_fetched_at": price_fetched_at,
                        **(
                            {"last_failure": ProductFailure.out_of_stock}
                            if no_price
                            else {}
                        ),
                    }
                )
        except IntegrityError:
            existing = await self._get_by_identity(
                article, user_id, marketplace, wb_size_id
            )
            if existing is None:
                raise
            return existing

    async def _create_alert(
        self,
        user_id: int,
        product_id: int,
        target_price: int,
        direction: AlertDirection,
    ) -> Alert:
        if await self._find_duplicate(user_id, product_id, target_price, direction):
            raise DuplicateAlertError
        try:
            async with self._session.begin_nested():
                return await self._alerts.create(
                    {
                        "user_id": user_id,
                        "product_id": product_id,
                        "target_price": target_price,
                        "direction": direction,
                    }
                )
        except IntegrityError as exc:
            if await self._find_duplicate(user_id, product_id, target_price, direction):
                raise DuplicateAlertError from exc
            raise

    async def _find_duplicate(
        self,
        user_id: int,
        product_id: int,
        target_price: int,
        direction: AlertDirection,
        exclude_alert_id: int | None = None,
    ) -> bool:
        alerts = await self._alerts.get_by_user_and_product(user_id, product_id)
        return any(
            alert.id != exclude_alert_id
            and alert.direction is direction
            and alert.target_price == target_price
            for alert in alerts
        )
