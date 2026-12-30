"""The API side of the engine protocol: only the fields the client sent reach the engine."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import HTTPException

from retcom.autopaper.trader import StreamSender
from retcom.paper.commands import Envelope, SetLimits
from retcom.trading.bridge import RedisBridge
from retcom.trading.router import LimitsIn


class OneReply:
    """Redis stand-in: keeps the command and answers with ``reply`` (None = engine is silent)."""

    def __init__(self, reply: dict[str, Any] | None) -> None:
        self.reply, self.sent = reply, ""

    async def xadd(self, _stream: str, fields: dict[str, str], **_kw: Any) -> None:
        self.sent = fields["c"]

    async def blpop(self, keys: list[str], timeout: int) -> tuple[str, str] | None:
        return None if self.reply is None else (keys[0], json.dumps(self.reply))


@pytest.mark.parametrize("sender", [RedisBridge, StreamSender])
def test_only_sent_limits_reach_the_engine(sender: Any) -> None:
    r = OneReply({"ok": True, "data": {}})
    body = LimitsIn(daily_loss_limit="5000").model_dump(mode="json", exclude_unset=True)
    asyncio.run(sender(r).send({"op": "limits", "account_id": "u1-main"} | body))
    got = Envelope.model_validate_json(r.sent).cmd
    assert isinstance(got, SetLimits)
    assert got.model_fields_set == {"op", "account_id", "daily_loss_limit"}


def test_a_silent_engine_does_not_say_just_try_again() -> None:
    with pytest.raises(HTTPException) as e:
        asyncio.run(RedisBridge(OneReply(None)).send({"op": "cancel_all", "account_id": "u1-main"}))
    assert e.value.status_code == 503 and "Check your orders" in e.value.detail
