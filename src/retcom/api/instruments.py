from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.models import Instrument
from retcom.schemas import InstrumentCreate, InstrumentRead

router = APIRouter(prefix="/instruments", tags=["instruments"])


@router.get("", response_model=list[InstrumentRead])
def list_instruments(user: CurrentUser, session: SessionDep) -> list[Instrument]:
    return list(session.scalars(select(Instrument).order_by(Instrument.symbol)))


@router.post("", response_model=InstrumentRead, status_code=status.HTTP_201_CREATED)
def create_instrument(
    payload: InstrumentCreate, user: CurrentUser, session: SessionDep
) -> Instrument:
    instrument = Instrument(**payload.model_dump())
    session.add(instrument)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{payload.symbol} on {payload.exchange} already exists"
        ) from None
    session.refresh(instrument)
    return instrument
