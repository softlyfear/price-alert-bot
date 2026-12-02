"""Wildberries detail response models; unknown upstream fields are ignored.

Models are frozen because they represent the response at parse time. The client
selects products by ID and the minimum price among sizes with a price.
"""

from typing import Annotated

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field

from app.schemas.marketplace import StrictPriceKopecks
from app.schemas.marketplace import WbSizeId


class WbPrice(BaseModel):
    """The product price is in kopecks, before personal discounts."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    product: StrictPriceKopecks


class WbSize(BaseModel):
    """A size without stock can omit its price."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    price: WbPrice | None = None
    option_id: WbSizeId | None = Field(default=None, alias="optionId")
    name: Annotated[str | None, Field(max_length=150)] = None


class WbProduct(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: Annotated[int, Field(strict=True)]
    name: str
    sizes: list[WbSize]


class WbDetailResponse(BaseModel):
    """An empty products list is valid; its meaning is decided by the client."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    products: list[WbProduct]


class WbBatchResponse(BaseModel):
    """Keep entries raw so the client can isolate malformed cards."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    products: Annotated[list[object], Field(strict=True)]
