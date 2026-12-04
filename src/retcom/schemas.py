from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from retcom_market import Exchange


class InstrumentCreate(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    exchange: Exchange
    name: str = Field(min_length=1, max_length=200)
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")

    @field_validator("symbol")
    @classmethod
    def normalise_symbol(cls, v: str) -> str:
        return v.strip().upper()


class InstrumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    symbol: str
    exchange: Exchange
    name: str
    currency: str
    created_at: datetime


class QuoteRead(BaseModel):
    symbol: str
    exchange: Exchange
    price: Decimal  # serialised as a JSON string to keep exact value
    currency: str
    as_of: datetime


class HealthRead(BaseModel):
    status: str
    database: str
