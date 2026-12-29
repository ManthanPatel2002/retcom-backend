"""What leaves for the AI provider (owner's decision 2026-12-29, workspace PLAN.md).

Free model providers may keep prompts. So the model gets the question, market data and paper
positions as symbol and weight % only. Never sent: name, email, account names, rupee balances or
P&L, sizes worked out from the account's capital (they reveal it), saved preferences, or real
broker holdings (no chat tool reads those). The app still shows full amounts on its cards.

``for_model`` is the single gate: the data pack and every tool answer pass through it."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

WITHHELD = "Shown to the user in the app; not shared with you. Point to the card, give no amounts."
PORTFOLIO_KEYS = ("weights_pct", "hhi", "effective_positions", "flags", "unpriced")
SIZE_KEYS = ("quantity", "position_value_inr", "risk_inr", "costs_inr", "budget_inr", "capital_inr")
RISK_KEYS = ("daily_cap_pct", "used_pct", "open_positions", "phase", "risk_per_trade_pct")

_BUDGET = re.compile(r"\bbudget\s+[\d,]+(?:\.\d+)?")
_ADV = re.compile(r"\bPosition is [\d.]+% of ADV")
_RUPEES = re.compile(r"(?:₹|\bRs\.?|\bINR)\s?[\d,]+(?:\.\d+)?")
Data = dict[str, Any]


def clean_text(s: str) -> str:
    """Check messages without the numbers that come from the account's capital."""
    return _ADV.sub("Position is too large a share of ADV", _BUDGET.sub("budget", s))


def _from_account(source: Any) -> bool:
    return "paper account" in str(source or "")


def _portfolio(d: Data) -> Data:
    return {k: d[k] for k in PORTFOLIO_KEYS if k in d} | {"amounts": WITHHELD}


def _paper_results(_d: Data) -> Data:
    return {"accounts": WITHHELD}


def _plan_entry(d: Data) -> Data:
    out = {k: v for k, v in d.items() if k != "capital_source"}
    if out.get("plan"):
        out["plan"] = {**out["plan"], "size": WITHHELD}
    if v := out.get("validation"):
        out["validation"] = {**v, "reasons": [clean_text(r) for r in v.get("reasons", [])]}
    return out


def _position_size(d: Data) -> Data:
    if not _from_account(d.get("capital_source")):
        return d  # the user typed the capital in the question
    out = {k: v for k, v in d.items() if k not in SIZE_KEYS and k != "capital_source"}
    return out | {"size": "Withheld: it is based on the user's paper capital. " + WITHHELD}


def _plan_options(d: Data) -> Data:
    if not _from_account(d.get("budget_source")):
        return d
    out = {k: v for k, v in d.items() if k not in ("budget_inr", "budget_source")}
    out["reasons"] = [clean_text(r) for r in d.get("reasons", [])]
    out["structures"] = [
        {k: v for k, v in s.items() if k not in ("lots", "total_max_loss_inr")}
        for s in d.get("structures", [])
    ]
    return out


def _idea(d: Data) -> Data:
    idea = {k: v for k, v in d["idea"].items() if k not in ("quantity", "risk_inr")}
    check = idea.get("risk_check") or {}
    idea["risk_check"] = {k: v for k, v in check.items() if k != "risk_inr"} | {
        "reasons": [clean_text(_RUPEES.sub("[amount]", r)) for r in check.get("reasons", [])]
    }
    perf = d.get("paper_30d") or {}
    return {
        **d,
        "idea": idea,
        "risk_today": {k: d["risk_today"][k] for k in RISK_KEYS if k in d["risk_today"]},
        "paper_30d": {k: v for k, v in perf.items() if not k.endswith("_inr")},
    }


_GATES: dict[str, Callable[[Data], Data]] = {
    "review_portfolio": _portfolio,
    "get_paper_results": _paper_results,
    "plan_entry": _plan_entry,
    "calc_position_size": _position_size,
    "plan_options": _plan_options,
    "get_idea": _idea,
}


def for_model(tool: str, data: Data) -> Data:
    gate = _GATES.get(tool)
    return gate(data) if gate is not None and data else data
