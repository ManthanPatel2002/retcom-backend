"""Shared request types: agent ids are an allowlist taken from the registry (never free text)."""

from __future__ import annotations

from typing import Literal

AgentId = Literal[
    "news-trader", "fundamental-trader", "technical-trader", "fundtech-trader", "option-trader"
]
Horizon = Literal["intraday", "swing", "long_term"]
