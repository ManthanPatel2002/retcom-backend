from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from retcom_market import Exchange, MarketDataError, QuoteNotFoundError
from retcom_market.providers import QuoteProvider, YahooQuoteProvider

from retcom.auth.deps import CurrentUser
from retcom.schemas import QuoteRead

router = APIRouter(prefix="/quotes", tags=["quotes"])


def get_quote_provider() -> QuoteProvider:
    return YahooQuoteProvider()


@router.get("/{symbol}", response_model=QuoteRead)
def get_quote(
    symbol: str,
    user: CurrentUser,
    provider: Annotated[QuoteProvider, Depends(get_quote_provider)],
    exchange: Exchange = Exchange.NSE,
) -> QuoteRead:
    try:
        quote = provider.get_quote(symbol, exchange)
    except QuoteNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except MarketDataError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None
    return QuoteRead(
        symbol=quote.symbol,
        exchange=quote.exchange,
        price=quote.price,
        currency=quote.currency,
        as_of=quote.as_of,
    )
