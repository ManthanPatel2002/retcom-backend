"""/api/v1/strategies: strategy registry, leaderboard (paper + backtest), versions and changes."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from retcom_market.advisor import db as adb
from retcom_market.advisor import perf as pf
from retcom_market.advisor import scan, store
from sqlalchemy import func, select

from retcom.advisor_api import jobs
from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/strategies", tags=["strategies"])


def leaderboard_rows(db: Any) -> list[dict[str, Any]]:
    """One row per strategy: latest non-retired version + its backtest OOS metrics, plus paper
    results from closed advisor trades. Sorted by paper net P&L, then backtest PF; nothing is
    dropped for being negative."""
    paper = pf.by_group(store.closed_outcomes(db))
    versions = db.scalars(
        select(adb.StrategyVersion)
        .where(adb.StrategyVersion.status != "retired")
        .order_by(adb.StrategyVersion.strategy_id, adb.StrategyVersion.version.desc())
    ).all()
    latest: dict[str, adb.StrategyVersion] = {}
    for v in versions:
        latest.setdefault(v.strategy_id, v)
    ids = sorted(set(latest) | set(paper))
    rows = []
    for sid in ids:
        v = latest.get(sid)
        m = paper.get(sid)
        oos = ((v.metrics or {}).get("out_of_sample") if v else None) or {}
        rows.append(
            {
                "strategy_id": sid,
                "version": v.version if v else None,
                "status": v.status if v else "paper_only",
                "paper": m.as_dict() if m else None,
                "backtest_oos": oos or None,
                "passed_backtest_gates": bool((v.metrics or {}).get("passed_backtest_gates"))
                if v
                else False,
            }
        )

    def key(r: dict[str, Any]) -> tuple[Decimal, Decimal]:
        pn = (r["paper"] or {}).get("net_pnl_inr")
        pfac = (r["backtest_oos"] or {}).get("profit_factor")
        return (Decimal(str(pn)) if pn else Decimal(0), Decimal(str(pfac)) if pfac else Decimal(0))

    rows.sort(key=key, reverse=True)
    return rows


@router.get("/leaderboard")
def leaderboard(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return {"as_of": datetime.now(UTC).isoformat(), "items": leaderboard_rows(db)}


@router.get("/registry")
def registry(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """Every strategy version (newest first per strategy), with its stored backtest metrics."""
    rows = db.scalars(
        select(adb.StrategyVersion).order_by(
            adb.StrategyVersion.strategy_id, adb.StrategyVersion.version.desc()
        )
    ).all()
    return {
        "items": [
            {
                "strategy_id": v.strategy_id,
                "version": v.version,
                "status": v.status,
                "created_at": v.created_at.isoformat(),
                "params": v.params,
                "metrics": v.metrics or {},
            }
            for v in rows
        ]
    }


@router.get("/changes")
def changes(
    user: CurrentUser, db: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 30
) -> dict[str, Any]:
    """Improvement proposals and their outcomes (proposed / shadow / adopted / rejected / rolled back)."""
    rows = db.scalars(select(adb.Change).order_by(adb.Change.created_at.desc()).limit(limit)).all()
    return {
        "items": [
            {
                "id": c.id,
                "created_at": c.created_at.isoformat(),
                "kind": c.kind,
                "target": c.target,
                "hypothesis": c.hypothesis,
                "before": c.before,
                "after": c.after,
                "before_metrics": c.before_metrics,
                "after_metrics": c.after_metrics,
                "status": c.status,
                "evidence": c.evidence,
                "rollback_of": c.rollback_of,
            }
            for c in rows
        ]
    }


class BacktestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: int = Field(default=5, ge=1, le=20)


BACKTEST = jobs.JobSpec(kind="backtest", cooldown_s=600, timeout_s=1800)


def summarize_backtest(raw: bytes, at: datetime) -> dict[str, Any]:
    doc = jobs.parse_json_doc(raw)
    if doc is None or not isinstance(doc.get("setups"), dict):
        return {"status": "failed", "reason": "bad output"}
    return {
        "status": "done",
        "universe": doc.get("universe"),
        "total_trades": doc.get("total_trades"),
        "setups": doc["setups"],
        "params": doc.get("params"),
        "note": doc.get("note"),
        "dry_run": doc.get("dry_run"),
    }


@router.post("/backtest", status_code=202)
async def start_backtest(body: BacktestIn, user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    """Walk-forward swing backtest, read-only (--dry-run: never changes the registry);
    at most once per 10 minutes app-wide."""
    out = await jobs.start(
        r,
        BACKTEST,
        user.id,
        ["backtest", "--step", str(body.step), "--dry-run"],
        summarize_backtest,
        {"step": body.step},
    )
    if not out["started"]:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"A backtest ran recently. Try again in {out['retry_after_s']} s.",
            headers={"Retry-After": str(out["retry_after_s"])},
        )
    return out


@router.get("/backtest")
async def backtest_state(user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    return await jobs.last(r, BACKTEST)


# ---------------------------------------------------------------- Strategy Lab: new / clone / decide
# Swing template parameter ranges [Strategy] (complexity budget: knowledge 17-quant/robustness-testing.md §7).
D = Decimal


class SwingParamsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rsi_lo: Annotated[Decimal, Field(ge=D(20), le=D(60), decimal_places=1)]
    rsi_hi: Annotated[Decimal, Field(ge=D(30), le=D(80), decimal_places=1)]
    vol_mult: Annotated[Decimal, Field(ge=D(1), le=D(3), decimal_places=2)]
    t1_r: Annotated[Decimal, Field(ge=D(1), le=D(4), decimal_places=2)]
    t2_r: Annotated[Decimal, Field(ge=D("1.5"), le=D(6), decimal_places=2)]
    hold: Annotated[int, Field(ge=5, le=40)]
    rs_min: Annotated[Decimal, Field(ge=D(0), le=D(99), decimal_places=0)]

    def checked(self) -> SwingParamsIn:
        if self.rsi_lo >= self.rsi_hi:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "RSI low must be below RSI high."
            )
        if self.t1_r >= self.t2_r:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "Target 1 must be below target 2."
            )
        return self


class ProposalIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    hypothesis: Annotated[str, Field(min_length=5, max_length=500)]
    params: SwingParamsIn


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["accept", "reject"]


CHANGE_BT = jobs.JobSpec(kind="change_backtest", cooldown_s=600, timeout_s=1800)
MAX_OPEN = 20


def _admin(user: Any) -> None:
    if getattr(user, "role", "user") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an admin can change strategies.")


def active_swing(db: Any) -> dict[str, str]:
    v = db.scalars(
        select(adb.StrategyVersion)
        .where(adb.StrategyVersion.strategy_id == "swing", adb.StrategyVersion.status == "approved")
        .order_by(adb.StrategyVersion.version.desc())
    ).first()
    return scan.SwingParams.from_dict(v.params).as_dict() if v else scan.SwingParams().as_dict()


def summarize_change(raw: bytes, at: datetime) -> dict[str, Any]:
    doc = jobs.parse_json_doc(raw)
    if doc is None or "change_id" not in doc:
        return {"status": "failed", "reason": "bad output"}

    def brief(g: Any) -> dict[str, Any]:
        g = g if isinstance(g, dict) else {}
        rob = g.get("robustness") or {}
        return {
            "out_of_sample": g.get("out_of_sample"),
            "passed_backtest_gates": bool(g.get("passed_backtest_gates")),
            "gates_not_run": g.get("gates_not_run"),
            "robustness": {
                k: rob.get(k)
                for k in (
                    "trades",
                    "win_rate",
                    "win_rate_ci95",
                    "deflated_sharpe",
                    "pbo",
                    "monte_carlo",
                    "anti_fake",
                    "passed",
                )
            },
        }

    return {
        "status": "done",
        "change_id": doc["change_id"],
        "result": doc.get("status"),
        "before": brief(doc.get("before")),
        "after": brief(doc.get("after")),
    }


@router.get("/swing/params")
def swing_params(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """Active swing parameters (the starting point for Clone / New) and whether you can edit."""
    return {"active": active_swing(db), "can_edit": user.role == "admin"}


async def _start_change_backtest(r: Any, uid: int, cid: int) -> dict[str, Any]:
    return await jobs.start(
        r,
        CHANGE_BT,
        uid,
        ["change", "backtest", "--id", str(int(cid)), "--step", "5"],
        summarize_change,
        {"change_id": cid},
    )


@router.post("/proposals", status_code=201)
async def propose(
    body: ProposalIn, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    """Clone / New: record a parameter proposal and start its before/after backtest."""
    _admin(user)
    after = body.params.checked().model_dump()
    after_s = scan.SwingParams.from_dict({k: str(v) for k, v in after.items()}).as_dict()
    before = active_swing(db)
    if after_s == before:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Change at least one parameter.")
    n_open = db.scalar(
        select(func.count()).select_from(adb.Change).where(adb.Change.status == "proposed")
    )
    if int(n_open or 0) >= MAX_OPEN:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Too many open proposals.")
    ch = adb.Change(
        kind="swing_params",
        target="swing",
        hypothesis=body.hypothesis,
        before=before,
        after=after_s,
        status="proposed",
        evidence={"source": "strategy_lab", "user_id": user.id},
    )
    db.add(ch)
    db.commit()
    job = await _start_change_backtest(r, user.id, ch.id)
    return {"change_id": ch.id, "status": "proposed", "backtest": job}


@router.post("/changes/{cid}/backtest", status_code=202)
async def backtest_change(
    cid: int, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    _admin(user)
    ch = db.get(adb.Change, cid)
    if ch is None or ch.kind != "swing_params":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
    if ch.status not in ("proposed", "backtest_failed", "shadow"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Change is {ch.status}.")
    out = await _start_change_backtest(r, user.id, cid)
    if not out["started"]:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"A backtest ran recently. Try again in {out['retry_after_s']} s.",
            headers={"Retry-After": str(out["retry_after_s"])},
        )
    return out


@router.get("/changes/backtest")
async def change_backtest_state(user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    return await jobs.last(r, CHANGE_BT)


@router.post("/changes/{cid}/decision")
async def decide(cid: int, body: DecisionIn, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """Accept (only after the backtest gates passed → paper testing, not live) or reject.
    Runs the advisor CLI so the CHANGELOG and status rules live in one place."""
    _admin(user)
    ch = db.get(adb.Change, cid)
    if ch is None or ch.kind != "swing_params":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
    allowed = {"accept": ("shadow",), "reject": ("proposed", "shadow", "backtest_failed")}
    if ch.status not in allowed[body.decision]:
        why = (
            "it has not passed the backtest gates"
            if body.decision == "accept"
            else f"it is {ch.status}"
        )
        raise HTTPException(status.HTTP_409_CONFLICT, f"Cannot {body.decision}: {why}.")
    code, doc = await jobs.run_once(["change", body.decision, "--id", str(int(cid))])
    if code != 0 or doc is None:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "The advisor could not record the decision."
        )
    return {"change_id": cid, "status": doc.get("status"), "version": doc.get("version")}
