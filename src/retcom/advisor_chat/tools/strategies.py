"""Strategy and paper tools: list_strategies, get_strategy, get_paper_results, get_recommendations,
request_backtest, request_research. Read-only except the two admin-only requests:
``request_backtest`` reuses the read-only walk-forward job (``--dry-run``) and ``request_research``
queues an idea through the agents service. No tool changes a lifecycle status (approval stays in
the app, by the user)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal, get_args

from pydantic import Field
from retcom_market.advisor import db as adb
from retcom_market.agents import lifecycle
from sqlalchemy import func, select

from retcom.advisor_api import jobs
from retcom.advisor_chat.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolInput,
    ToolResult,
    register,
)
from retcom.advisor_chat.tools.common import inr
from retcom.agents_api import service as agents_svc
from retcom.agents_api.types import AgentId, Horizon
from retcom.paper import models as pm
from retcom.strategies_api.router import BACKTEST, leaderboard_rows, summarize_backtest

MAX_METRIC_KEYS = 24
MAX_LINEAGE = 10


def _scalars(d: Any) -> dict[str, Any]:
    if not isinstance(d, dict):
        return {}
    out = {k: v for k, v in d.items() if isinstance(v, str | int | float | bool) or v is None}
    return dict(list(out.items())[:MAX_METRIC_KEYS])


def _lifecycle(ctx: ToolContext, v: adb.StrategyVersion) -> dict[str, Any]:
    """Validation label, whether it may produce ideas now, and what approval would still need."""
    elig = lifecycle.trade_eligibility(ctx.db, v.strategy_id, v.version)
    try:
        lifecycle.approval_evidence(v)
        missing: list[str] = []
    except lifecycle.LifecycleError as e:
        missing = [m.strip() for m in str(e).removeprefix("cannot approve:").split(";")]
    return {
        "validation": elig.validation,
        "may_produce_ideas": elig.allowed,
        "not_eligible_reason": elig.reason or None,
        "approval_missing": missing if v.status != "approved" else [],
    }


def _lineage(ctx: ToolContext, strategy_id: str) -> list[dict[str, Any]]:
    """Recent logged lifecycle changes (status moves, new versions, rollbacks)."""
    c = adb.Change
    rows = ctx.db.scalars(
        select(c)
        .where(c.kind == "strategy_status", c.target.like(f"{strategy_id} v%"))
        .order_by(c.created_at.desc(), c.id.desc())
        .limit(MAX_LINEAGE)
    ).all()
    return [
        {
            "at": r.created_at.isoformat(),
            "target": r.target,
            "note": r.hypothesis[:200],
            "before": _scalars(r.before),
            "after": _scalars(r.after),
            "rollback_of": r.rollback_of,
        }
        for r in rows
    ]


class EmptyIn(ToolInput):
    pass


async def list_strategies(a: EmptyIn, ctx: ToolContext) -> ToolResult:
    rows = leaderboard_rows(ctx.db)
    passing = sum(1 for r in rows if r["passed_backtest_gates"])
    return ToolResult(
        tool="list_strategies",
        ok=True,
        as_of=ctx.now,
        sources=["advisor.strategy_versions", "advisor.paper_trades"],
        data={
            "strategies": rows[:40],
            "count": len(rows),
            "passed_backtest_gates": passing,
            "note": "Backtest numbers are out-of-sample walk-forward results, not forecasts.",
        },
    )


class StrategyIn(ToolInput):
    strategy_id: Annotated[str, Field(pattern=r"^[a-z0-9_]{2,40}$")]


async def get_strategy(a: StrategyIn, ctx: ToolContext) -> ToolResult:
    sv, bt = adb.StrategyVersion, adb.StrategyBacktest
    versions = ctx.db.scalars(
        select(sv).where(sv.strategy_id == a.strategy_id).order_by(sv.version.desc()).limit(5)
    ).all()
    if not versions:
        raise ToolError("not_found", f"No strategy {a.strategy_id} in the registry.")
    tests = ctx.db.scalars(
        select(bt).where(bt.strategy_id == a.strategy_id).order_by(bt.created_at.desc()).limit(6)
    ).all()
    return ToolResult(
        tool="get_strategy",
        ok=True,
        as_of=ctx.now,
        sources=[f"strategy:{a.strategy_id}:v{versions[0].version}"]
        + [f"backtest:{t.id}" for t in tests],
        data={
            "strategy_id": a.strategy_id,
            "versions": [
                {
                    "version": v.version,
                    "status": v.status,
                    "agent": v.agent,
                    "horizon": v.horizon,
                    "created_at": v.created_at.isoformat(),
                    "status_note": v.status_note,
                    "params": _scalars(v.params),
                    "metrics": _scalars(v.metrics),
                    "out_of_sample": _scalars((v.metrics or {}).get("out_of_sample")),
                    **_lifecycle(ctx, v),
                }
                for v in versions
            ],
            "lineage": _lineage(ctx, a.strategy_id),
            "backtests": [
                {
                    "id": t.id,
                    "kind": t.kind,
                    "split": t.split,
                    "version": t.strategy_version,
                    "start": t.start_day.isoformat(),
                    "end": t.end_day.isoformat(),
                    "trades": t.trades,
                    "synthetic": t.synthetic,
                    "metrics": _scalars((t.report or {}).get("metrics")),
                    "gates": _scalars((t.report or {}).get("gates")),
                    "cost_basis": _scalars((t.report or {}).get("cost_basis")),
                    "provenance": _scalars((t.report or {}).get("provenance")),
                }
                for t in tests
            ],
            "lifecycle_note": "Only 'approved' versions are validated and may feed "
            "recommendations. Approval needs the recorded gates and is done by the user in the "
            "app, never through chat.",
        },
    )


async def get_paper_results(a: EmptyIn, ctx: ToolContext) -> ToolResult:
    """The signed-in user's own paper accounts only (ownership from the server context)."""
    acc, pos = pm.Account, pm.Position
    accounts = ctx.db.scalars(
        select(acc).where(acc.owner_user_id == ctx.user_id, acc.active).limit(20)
    ).all()
    if not accounts:
        raise ToolError("no_data", "You have no paper accounts yet.")
    out = []
    for ac in accounts:
        realized, charges, open_n = ctx.db.execute(
            select(
                func.coalesce(func.sum(pos.realized), 0),
                func.coalesce(func.sum(pos.charges), 0),
                func.count().filter(pos.qty != 0),
            ).where(pos.account_id == ac.id)
        ).one()
        out.append(
            {
                "account": ac.name,
                "kind": ac.kind,
                "capital_inr": inr(ac.capital),
                "realized_pnl_inr": inr(realized),
                "charges_inr": inr(charges),
                "open_positions": int(open_n),
            }
        )
    return ToolResult(
        tool="get_paper_results",
        ok=True,
        as_of=ctx.now,
        sources=["paper.accounts", "paper.positions"],
        data={"accounts": out, "note": "Paper trading results; not real money."},
    )


class BacktestIn(ToolInput):
    step: Annotated[int, Field(ge=1, le=10)] = 5


async def request_backtest(a: BacktestIn, ctx: ToolContext) -> ToolResult:
    if ctx.redis is None:
        raise ToolError("unavailable", "The job queue is not available.")
    out = await jobs.start(
        ctx.redis,
        BACKTEST,
        ctx.user_id,
        ["backtest", "--step", str(a.step), "--dry-run"],
        summarize_backtest,
        {"step": a.step},
    )
    if not out["started"]:
        raise ToolError(
            "rate_limited", f"A backtest ran recently; retry in {out['retry_after_s']} s."
        )
    return ToolResult(
        tool="request_backtest",
        ok=True,
        as_of=ctx.now,
        sources=["job:backtest"],
        data={
            "started": True,
            "note": "Read-only walk-forward run; results "
            "appear on the Strategies page. It never changes a strategy.",
        },
    )


register(
    Tool(
        "list_strategies",
        "Strategy leaderboard: latest version per strategy, status, "
        "out-of-sample backtest metrics, paper results, gate status.",
        EmptyIn,
        list_strategies,
    )
)
register(
    Tool(
        "get_strategy",
        "One strategy: versions, statuses, parameters, backtest and walk-"
        "forward reports with gates.",
        StrategyIn,
        get_strategy,
    )
)
register(
    Tool(
        "get_paper_results",
        "The user's own paper accounts: capital, realized P&L, charges, open positions.",
        EmptyIn,
        get_paper_results,
    )
)
register(
    Tool(
        "request_backtest",
        "Admin only: start the read-only walk-forward swing backtest.",
        BacktestIn,
        request_backtest,
        admin_only=True,
        timeout_s=10,
    )
)


class RecsIn(ToolInput):
    style: Literal["intraday", "swing", "long_term", "options"] | None = None
    limit: Annotated[int, Field(ge=1, le=10)] = 5


REC_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
REC_KEYS = (
    "id",
    "created_at",
    "valid_until",
    "live",
    "status",
    "style",
    "strategy_id",
    "strategy_version",
    "validation",
    "symbol",
    "side",
    "entry",
    "stop_loss",
    "targets",
    "reward_risk",
    "confidence_band",
    "confidence_note",
    "why",
)


async def get_recommendations(a: RecsIn, ctx: ToolContext) -> ToolResult:
    """Published (leader book) paper recommendations from the batch pipeline, live ones only."""
    from retcom.advisor_api import service as adv

    cards = adv.list_recs(ctx.db, ctx.now, a.style, True, 50)
    items: list[dict[str, Any]] = []
    withheld = 0
    for c in cards:
        sid, ver = c.get("strategy_id"), c.get("strategy_version")
        # the strategy may have been suspended or retired since publication
        if (
            isinstance(sid, str)
            and isinstance(ver, int)
            and not lifecycle.trade_eligibility(ctx.db, sid, ver).allowed
        ):
            withheld += 1
            continue
        items.append({k: c.get(k) for k in REC_KEYS})
        if len(items) >= a.limit:
            break
    return ToolResult(
        tool="get_recommendations",
        ok=True,
        as_of=ctx.now,
        sources=[f"rec:{i['id']}" for i in items] or ["advisor.recommendations"],
        data={
            "count": len(items),
            "items": items,
            "withheld_not_eligible": withheld,
            "note": "Paper recommendations from the app's validated pipeline; none means no "
            "setup passed every rule today.",
        },
    )


register(
    Tool(
        "get_recommendations",
        "Live published paper recommendations from the app's "
        "pipeline (already risk-checked), optionally by style.",
        RecsIn,
        get_recommendations,
    )
)


class IdeaIn(ToolInput):
    rec_id: Annotated[str, Field(pattern=REC_ID)]


IDEA_KEYS = (
    *REC_KEYS,
    "timeframe",
    "sector",
    "agent",
    "book",
    "quantity",
    "risk_inr",
    "risk_pct",
    "headline",
    "evidence_note",
    "reasons",
    "factors",
    "risk_check",
    "invalidation",
    "news_check",
    "events_in_window",
    "missing_inputs",
    "data_quality",
)


async def get_idea(a: IdeaIn, ctx: ToolContext) -> ToolResult:
    """One published idea as its detail page shows it, with today's risk, regime and 30-day results."""
    from retcom.advisor_api import service as adv

    d = adv.detail(ctx.db, a.rec_id, ctx.now)
    if d is None:
        raise ToolError("not_found", "This idea does not exist any more.")
    return ToolResult(
        tool="get_idea",
        ok=True,
        as_of=datetime.fromisoformat(d["created_at"]),
        stale=not d["live"],
        sources=[f"rec:{a.rec_id}"],
        missing=list(d["missing_inputs"]),
        data={
            "idea": {k: d.get(k) for k in IDEA_KEYS}
            | {"outcome_r": (d.get("outcome") or {}).get("r_multiple")},
            "risk_today": adv.risk_today(ctx.db, ctx.now),
            "regime": adv.regime(ctx.db),
            "paper_30d": adv.performance(ctx.db, ctx.now, 30)["overall"],
            "note": "Published levels of a paper idea. Confidence is a ranking score, not a "
            "probability of profit.",
        },
    )


register(
    Tool(
        "get_idea",
        "One published paper idea by its id: levels, reasons, agent factors, risk check, plus "
        "today's risk use, the regime and 30-day paper results.",
        IdeaIn,
        get_idea,
    )
)


class ResearchIn(ToolInput):
    agent: AgentId
    horizon: Horizon | None = None
    idea: Annotated[str, Field(min_length=10, max_length=1000)]


# The user's own words must ask for it: a model reading retrieved text cannot file one alone.
_ASKED = re.compile(r"\b(research|strategy idea|idea for)\b", re.IGNORECASE)


async def request_research(a: ResearchIn, ctx: ToolContext) -> ToolResult:
    if not _ASKED.search(str(ctx.extras.get("user_text") or "")):
        raise ToolError("forbidden", "File a research request only when the user asks.")
    if ctx.redis is None:
        raise ToolError("unavailable", "The rate limiter is not available.")
    if not await agents_svc.write_allowed(ctx.redis, ctx.user_id, ctx.now):
        raise ToolError("rate_limited", "Too many agent changes. Please wait a minute.")
    row = agents_svc.file_research(ctx.db, ctx.user_id, a.agent, a.horizon, a.idea)
    return ToolResult(
        tool="request_research",
        ok=True,
        as_of=ctx.now,
        sources=[f"research_request:{row.id}"],
        data={
            "id": row.id,
            "status": row.status,
            "agent": a.agent,
            "note": "Queued for the agent's next improvement run. A resulting strategy starts as "
            "a candidate and needs backtest gates, paper results and your approval in the app.",
        },
    )


register(
    Tool(
        "request_research",
        "Admin only, and only when the user asks: queue a strategy research idea for one "
        "trader agent (agents: " + ", ".join(get_args(AgentId)) + ").",
        ResearchIn,
        request_research,
        admin_only=True,
        timeout_s=10,
    )
)
