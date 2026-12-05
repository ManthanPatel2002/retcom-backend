"""Trade journal: FIFO round trips from paper fills, graded on process vs outcome.

Knowledge: 08-behaviour-and-compliance/trading-psychology.md section 1 (process vs outcome; a single
trade's result says little) and section 2 (moving the stop = loss > 1R; cutting winners early;
FOMO chasing = entry far from the trigger).
[Strategy] thresholds (our choices, not facts): stop respected when loss <= 1.1R; chase when the
average entry is > 1% worse than the planned entry; early exit when a win is < 80% of the planned
target's R. Only trades linked to a recommendation (tag ``rec:<id>``) have a plan to grade against;
manual trades are listed but not graded.

Money is Decimal (INR); R multiples are Decimal ratios."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

STOP_SLACK_R = Decimal("1.1")
CHASE_PCT = Decimal(1)
EARLY_EXIT_SHARE = Decimal("0.8")
Q2 = Decimal("0.01")


@dataclass(frozen=True)
class FillIn:
    token: str
    side: str  # BUY | SELL
    qty: int
    price: Decimal
    product: str
    tag: str
    charges: Decimal
    ts: datetime


@dataclass(frozen=True)
class Plan:
    side: str
    entry: Decimal
    stop: Decimal
    target: Decimal | None
    label: str


@dataclass
class Trip:
    token: str
    product: str
    side: str  # direction of the opening fill
    qty: int = 0
    entry_value: Decimal = Decimal(0)
    exit_value: Decimal = Decimal(0)
    charges: Decimal = Decimal(0)
    opened: datetime | None = None
    closed: datetime | None = None
    tag: str = ""
    lots: deque[tuple[int, Decimal]] = field(default_factory=deque)


def round_trips(fills: list[FillIn]) -> list[Trip]:
    """Closed round trips per (token, product), FIFO, in time order. Open remainders are skipped."""
    out: list[Trip] = []
    open_: dict[tuple[str, str], Trip] = {}
    for f in sorted(fills, key=lambda x: x.ts):
        if f.qty <= 0:
            continue
        key = (f.token, f.product)
        t = open_.get(key)
        if t is None:
            t = Trip(f.token, f.product, f.side, opened=f.ts, tag=f.tag)
            open_[key] = t
        if f.side == t.side:
            t.lots.append((f.qty, f.price))
            t.qty += f.qty
            t.entry_value += f.price * f.qty
            t.charges += f.charges
            continue
        remaining = f.qty
        per_unit_charge = f.charges / f.qty
        while remaining and t.lots:
            q, px = t.lots[0]
            take = min(q, remaining)
            t.exit_value += f.price * take
            t.charges += per_unit_charge * take
            remaining -= take
            if take == q:
                t.lots.popleft()
            else:
                t.lots[0] = (q - take, px)
        t.closed = f.ts
        if not t.lots:
            out.append(t)
            del open_[key]
            if remaining:  # flipped: the rest opens a new trip the other way
                nt = Trip(f.token, f.product, f.side, opened=f.ts, tag=f.tag)
                nt.lots.append((remaining, f.price))
                nt.qty = remaining
                nt.entry_value = f.price * remaining
                open_[key] = nt
    return out


def _q(x: Decimal) -> Decimal:
    return x.quantize(Q2, rounding=ROUND_HALF_UP)


def grade(t: Trip, plan: Plan | None) -> dict[str, Any]:
    """Grade A-D with a one-line reason, or ungraded ("-") when there is no plan."""
    sign = 1 if t.side == "BUY" else -1
    avg_in = t.entry_value / t.qty
    avg_out = t.exit_value / t.qty
    gross = (t.exit_value - t.entry_value) * sign
    net = gross - t.charges
    base: dict[str, Any] = {
        "avg_entry": str(_q(avg_in)),
        "avg_exit": str(_q(avg_out)),
        "net_pnl": str(_q(net)),
        "charges": str(_q(t.charges)),
        "r_multiple": None,
    }
    if plan is None or plan.side != t.side:
        return {**base, "grade": "-", "note": "Manual trade: no plan to grade against."}
    risk_unit = abs(plan.entry - plan.stop)
    if risk_unit == 0 or plan.entry <= 0:
        return {**base, "grade": "-", "note": "Plan has no distance to the stop; cannot grade."}
    r = _q((avg_out - avg_in) * sign / risk_unit)
    base["r_multiple"] = str(r)
    chase = (avg_in - plan.entry) * sign / plan.entry * 100 > CHASE_PCT
    stop_broken = r < -STOP_SLACK_R
    target_r = abs(plan.target - plan.entry) / risk_unit if plan.target is not None else None
    if stop_broken:
        return {
            **base,
            "grade": "D",
            "note": f"Loss of {-r}R is past the stop: the stop was not respected.",
        }
    if r > 0 and chase:
        return {
            **base,
            "grade": "C",
            "note": "Win, but the entry chased more than 1% past the plan: lucky, not repeatable.",
        }
    if r <= 0 and chase:
        return {
            **base,
            "grade": "D",
            "note": "Chased the entry and lost: avoid entries far from the plan.",
        }
    if r <= 0:
        return {
            **base,
            "grade": "B",
            "note": "Followed the plan; the stop limited the loss. Bad luck: repeat.",
        }
    if target_r is not None and r < target_r * EARLY_EXIT_SHARE:
        left = _q(target_r - r)
        return {
            **base,
            "grade": "B",
            "note": f"Early exit left {left}R on the table: trail the stop instead.",
        }
    return {**base, "grade": "A", "note": "Followed the plan and reached the target. Keep."}


def journal(
    fills: list[FillIn], plans: dict[str, Plan], symbols: dict[str, str]
) -> list[dict[str, Any]]:
    rows = []
    for t in round_trips(fills):
        rec_id = t.tag[4:] if t.tag.startswith("rec:") else None
        plan = plans.get(rec_id) if rec_id else None
        g = grade(t, plan)
        rows.append(
            {
                "token": t.token,
                "symbol": symbols.get(t.token, t.token),
                "product": t.product,
                "side": t.side,
                "qty": t.qty,
                "opened_at": t.opened.isoformat() if t.opened else None,
                "closed_at": t.closed.isoformat() if t.closed else None,
                "source": plan.label if plan else "Manual",
                "rec_id": rec_id if plan else None,
                "currency": "INR",
                **g,
            }
        )
    rows.sort(key=lambda x: x["closed_at"] or "", reverse=True)
    return rows


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    graded = [r for r in rows if r["grade"] != "-"]
    counts: dict[str, int] = defaultdict(int)
    for r in graded:
        counts[r["grade"]] += 1
    good_process = sum(1 for r in graded if r["grade"] in ("A", "B"))
    return {
        "trades": len(rows),
        "graded": len(graded),
        "by_grade": dict(counts),
        "discipline_pct": None
        if not graded
        else str(_q(Decimal(good_process) / Decimal(len(graded)) * 100)),
        "net_pnl": str(_q(sum((Decimal(r["net_pnl"]) for r in rows), Decimal(0)))),
    }
