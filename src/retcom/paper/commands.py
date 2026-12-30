"""Commands from the API to the paper engine (Redis stream ``paper:cmd``). Strict schemas: unknown
fields are rejected. The API checks account ownership before sending; the engine re-validates the
shape and trusts nothing else in the payload."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from retcom_market.sim.engine import Exits, OrderRequest
from retcom_market.sim.types import OrderType, Product, Side, Validity

AccountId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")]
Token = Annotated[str, Field(pattern=r"^\d{1,20}$")]
OrderId = Annotated[str, Field(pattern=r"^[A-Z]{2}\d{8}$")]
Price = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=6)]
Money = Annotated[Decimal, Field(gt=0, le=Decimal(1000000000), decimal_places=4)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExitsIn(_Strict):
    target: Price | None = None
    stop: Price | None = None
    trail: Price | None = None


ENGINE_TAGS = ("AUTO", "TARGET", "STOP")


class OrderIn(_Strict):
    token: Token
    side: Side
    qty: int = Field(gt=0, le=10_000_000)
    order_type: OrderType = OrderType.MARKET
    product: Product = Product.MIS
    validity: Validity = Validity.DAY
    price: Price | None = None
    trigger: Price | None = None
    ttl_offset: Price | None = None
    exits: ExitsIn | None = None
    tag: str = Field(default="", max_length=40, pattern=r"^[A-Za-z0-9_:.-]*$")
    amo: bool = False

    @field_validator("tag")
    @classmethod
    def _not_an_engine_tag(cls, v: str) -> str:
        """The engine trusts its own exits and square-offs: they pass the kill switch and the loss
        limit. A client must not be able to ask for that."""
        if v.startswith(ENGINE_TAGS):
            raise ValueError("this tag is reserved for the engine")
        return v

    def to_request(self, account_id: str, client_key: str | None) -> OrderRequest:
        ex = self.exits
        return OrderRequest(
            account_id=account_id,
            token=self.token,
            side=self.side,
            qty=self.qty,
            order_type=self.order_type,
            product=self.product,
            validity=self.validity,
            price=self.price,
            trigger=self.trigger,
            ttl_offset=self.ttl_offset,
            exits=Exits(ex.target, ex.stop, ex.trail) if ex else None,
            tag=self.tag,
            client_key=client_key,
            amo=self.amo,
        )


class PlaceOrder(_Strict):
    op: Literal["place"]
    account_id: AccountId
    order: OrderIn
    client_key: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class ModifyOrder(_Strict):
    op: Literal["modify"]
    account_id: AccountId
    order_id: OrderId
    price: Price | None = None
    trigger: Price | None = None
    qty: int | None = Field(default=None, gt=0, le=10_000_000)


class CancelOrder(_Strict):
    op: Literal["cancel"]
    account_id: AccountId
    order_id: OrderId


class CancelAll(_Strict):
    op: Literal["cancel_all"]
    account_id: AccountId


class PlaceBasket(_Strict):
    op: Literal["basket"]
    account_id: AccountId
    orders: list[OrderIn] = Field(min_length=1, max_length=20)
    combined: bool = True


class GttLeg(_Strict):
    trigger: Price
    order: OrderIn


class CreateGtt(_Strict):
    op: Literal["gtt_create"]
    account_id: AccountId
    token: Token
    legs: list[GttLeg] = Field(min_length=1, max_length=2)
    days: int = Field(default=365, ge=1, le=365)

    @model_validator(mode="after")
    def _same_token(self) -> CreateGtt:
        if any(leg.order.token != self.token for leg in self.legs):
            raise ValueError("GTT legs must use the GTT token")
        return self


class CancelGtt(_Strict):
    op: Literal["gtt_cancel"]
    account_id: AccountId
    gtt_id: OrderId


class ClosePosition(_Strict):
    op: Literal["close"]
    account_id: AccountId
    token: Token
    product: Product


class OpenAccount(_Strict):
    op: Literal["open_account"]
    account_id: AccountId
    capital: Money


class AddFunds(_Strict):
    op: Literal["add_funds"]
    account_id: AccountId
    amount: Money


class SetLimits(_Strict):
    """Only the fields that are sent change; ``null`` removes a limit."""

    op: Literal["limits"]
    account_id: AccountId
    max_order_value: Money | None = None
    max_open_orders: int = Field(default=200, ge=1, le=1000)
    daily_loss_limit: Money | None = None
    kill_switch: bool = False


Command = Annotated[
    PlaceOrder
    | ModifyOrder
    | CancelOrder
    | CancelAll
    | PlaceBasket
    | CreateGtt
    | CancelGtt
    | ClosePosition
    | OpenAccount
    | AddFunds
    | SetLimits,
    Field(discriminator="op"),
]


class Envelope(_Strict):
    """Wire format: request id (for the reply key) + one command."""

    rid: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    cmd: Command
