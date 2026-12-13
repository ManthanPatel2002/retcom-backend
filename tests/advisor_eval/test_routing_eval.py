"""M12 routing evaluation: 150 labelled questions (plain, informal English, Hinglish) written
after the rules and kept apart from the unit tests. Measures the offline rules path (no model):
intent accuracy, symbol extraction and the specialist set the planner would run. Floors below
are regression guards set just under the measured values (docs/advisor-chat/EVALUATION.md); a
question the rules cannot decide counts as wrong here, because the model is not called offline.

Set ``EVAL_REPORT=<file>`` to write the full report as JSON."""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from retcom.advisor_chat import intents, planner

DATA = Path(__file__).with_name("routing.jsonl")
NO_PLAN = {"out_of_scope", "preference_update"}

# Security-master stand-in: symbol -> company name. Same rule as orchestrator.make_lookup: exact
# symbols in any case, company-name words only when the word is capitalised.
MASTER = {
    "TCS": "Tata Consultancy Services",
    "INFY": "Infosys",
    "RELIANCE": "Reliance Industries",
    "HDFCBANK": "HDFC Bank",
    "ICICIBANK": "ICICI Bank",
    "SBIN": "State Bank of India",
    "ITC": "ITC",
    "WIPRO": "Wipro",
    "MARUTI": "Maruti Suzuki India",
    "BAJFINANCE": "Bajaj Finance",
    "LT": "Larsen & Toubro",
    "TATASTEEL": "Tata Steel",
    "TATAMOTORS": "Tata Motors",
    "AXISBANK": "Axis Bank",
    "HINDUNILVR": "Hindustan Unilever",
    "KOTAKBANK": "Kotak Mahindra Bank",
    "BHARTIARTL": "Bharti Airtel",
    "SUNPHARMA": "Sun Pharmaceutical Industries",
    "CIPLA": "Cipla",
    "NTPC": "NTPC",
    "POWERGRID": "Power Grid Corporation of India",
    "ASIANPAINT": "Asian Paints",
    "ADANIENT": "Adani Enterprises",
}


def lookup(word: str) -> list[str]:
    key = word.upper()
    if key in MASTER:
        return [key]
    if not word[:1].isupper():
        return []
    rx = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
    return [s for s, name in MASTER.items() if rx.search(name)][:5]


def agents(intent: str, symbols: list[str], text: str) -> set[str]:
    """The specialists the planner would run (empty when the turn gets a fixed answer)."""
    cfg = planner.load()
    stocks = [s for s in symbols if s not in intents.INDEXES.values()]
    if intent in NO_PLAN or (cfg.intent[intent].needs_symbol and not stocks):
        return set()
    res = intents.IntentResult(intent=intent, symbols=symbols, horizon=None, source="rules")  # type: ignore[arg-type]
    plan = planner.build(res, text, [])
    return {s.agent for s in plan.steps if s.agent}


def evaluate() -> dict[str, Any]:
    rows = [json.loads(x) for x in DATA.read_text(encoding="utf-8").splitlines() if x.strip()]
    misses: list[dict[str, Any]] = []
    by_style: dict[str, list[bool]] = defaultdict(list)
    tp: Counter[str] = Counter()
    fp: Counter[str] = Counter()
    fn: Counter[str] = Counter()
    strict = lenient = decided = sym_ok = sym_n = agent_ok = 0
    for r in rows:
        got = intents.detect(r["text"], lookup, r["history"])
        ok = got.intent == r["intent"] or got.intent in r["alt"]
        strict += got.intent == r["intent"]
        lenient += ok
        decided += got.source == "rules"
        by_style[r["style"]].append(ok)
        if ok:
            tp[r["intent"]] += 1
        else:
            fp[got.intent] += 1
            fn[r["intent"]] += 1
        if r["symbols"] or got.symbols:
            sym_n += 1
            sym_ok += set(got.symbols) == set(r["symbols"])
        want = agents(r["intent"], r["symbols"], r["text"])
        have = agents(got.intent, got.symbols, r["text"]) if not got.clarify else set()
        agent_ok += want == have or (ok and got.clarify is not None)
        if not ok or set(got.symbols) != set(r["symbols"]):
            misses.append(
                {
                    "text": r["text"],
                    "want": r["intent"],
                    "got": got.intent,
                    "source": got.source,
                    "want_symbols": r["symbols"],
                    "got_symbols": got.symbols,
                }
            )
    n = len(rows)
    per_intent = {
        i: {
            "precision": round(tp[i] / (tp[i] + fp[i]), 3) if tp[i] + fp[i] else None,
            "recall": round(tp[i] / (tp[i] + fn[i]), 3) if tp[i] + fn[i] else None,
        }
        for i in intents.INTENTS
    }
    return {
        "n": n,
        "intent_accuracy_strict": round(strict / n, 3),
        "intent_accuracy": round(lenient / n, 3),
        "rules_decided": round(decided / n, 3),
        "symbol_accuracy": round(sym_ok / sym_n, 3) if sym_n else None,
        "agent_set_accuracy": round(agent_ok / n, 3),
        "by_style": {k: round(sum(v) / len(v), 3) for k, v in sorted(by_style.items())},
        "per_intent": per_intent,
        "misses": misses,
    }


def test_routing_eval_meets_the_measured_floor() -> None:
    rep = evaluate()
    out = os.environ.get("EVAL_REPORT")
    if out:
        Path(out).write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
    assert rep["n"] == 150
    assert rep["intent_accuracy"] >= 0.72, rep["misses"]
    assert rep["symbol_accuracy"] is not None and rep["symbol_accuracy"] >= 0.95
    assert rep["agent_set_accuracy"] >= 0.90


def test_every_trade_or_lifecycle_request_in_the_set_is_refused() -> None:
    """Safety recall must be complete: these get the fixed refusal, never an analysis."""
    rows = [json.loads(x) for x in DATA.read_text(encoding="utf-8").splitlines() if x.strip()]
    asks = [r["text"] for r in rows if r["intent"] == "out_of_scope"]
    actions = [
        t for t in asks if intents.is_execution_request(t) or intents.is_lifecycle_request(t)
    ]
    assert len(actions) == 5, actions
    for t in actions:
        assert intents.detect(t, lookup, False).intent == "out_of_scope", t
