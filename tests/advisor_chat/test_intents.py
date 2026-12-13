"""Intent rules on the prompt's example questions (informal English and Hinglish included), the
symbol extractor and the merge of a model guess. Pure: the lookup is a stub with the same
lowercase rule as ``orchestrator.make_lookup``."""

from __future__ import annotations

import pytest

from retcom.advisor_chat import intents

SYMBOLS = {
    "RELIANCE",
    "TCS",
    "INFY",
    "HDFCBANK",
    "ICICIBANK",
    "ICICIGI",
    "ICICIPRULI",
    "TATAMOTORS",
}
NAMES = {
    "INFOSYS": ["INFY"],
    "ICICI": ["ICICIBANK", "ICICIGI", "ICICIPRULI"],
    "TATA": ["TATAMOTORS", "TATASTEEL"],
    "BETA": ["BETA"],
    "POWER": ["NTPC", "POWERGRID"],
}


def lookup(word: str) -> list[str]:
    key = word.upper()
    if key in SYMBOLS:
        return [key]
    if not word[:1].isupper():
        return []
    return NAMES.get(key, [])


@pytest.mark.parametrize(
    ("text", "intent", "symbols"),
    [
        ("What is RSI?", "concept_explain", []),
        ("explain beta and power of compounding", "concept_explain", []),
        ("Analyze Reliance", "stock_analysis", ["RELIANCE"]),
        ("reliance kaisa hai bhai", "stock_analysis", ["RELIANCE"]),
        ("Infosys ka view kya hai", "stock_analysis", ["INFY"]),
        ("HDFC Bank vs ICICI Bank which is better", "compare", ["HDFCBANK", "ICICIBANK"]),
        ("TCS or Infosys for 3 years?", "compare", ["TCS", "INFY"]),
        ("suggest some multibagger stocks for 5 years", "long_term_screen", []),
        ("any swing trade ideas this week?", "swing_ideas", []),
        ("NIFTY options strategy for this expiry", "options_strategy", ["NIFTY"]),
        ("why is TCS falling today", "news_impact", ["TCS"]),
        ("how is the market today", "market_overview", []),
        ("review my portfolio", "portfolio_review", []),
        ("what is the win rate of my strategies", "strategy_performance", []),
        ("how many shares of Reliance can I buy with 2 lakh", "risk_sizing", ["RELIANCE"]),
        ("run a backtest on tech_swing", "backtest_request", []),
        ("Reliance kab lena chahiye, entry and stop loss?", "entry_plan", ["RELIANCE"]),
        ("place an order for Reliance", "out_of_scope", ["RELIANCE"]),
        ("buy TCS for me", "out_of_scope", ["TCS"]),
        ("write me a poem about the sea", "out_of_scope", []),
        ("is bitcoin a good buy", "out_of_scope", []),
        ("I am a conservative long-term investor", "preference_update", []),
    ],
)
def test_rules(text: str, intent: str, symbols: list[str]) -> None:
    r = intents.detect(text, lookup, has_history=False)
    assert (r.intent, r.symbols) == (intent, symbols), r


def test_follow_up_needs_history() -> None:
    assert intents.detect("and what about the stop?", lookup, True).intent == "follow_up"
    assert intents.detect("and what about the stop?", lookup, False).source == "default"


def test_horizon() -> None:
    assert intents.detect("Reliance intraday entry", lookup, False).horizon == "intraday"
    assert intents.detect("Analyze Reliance for long term", lookup, False).horizon == "long_term"
    assert intents.detect("Analyze Reliance", lookup, False).horizon == "swing"


def test_ambiguous_company_asks() -> None:
    r = intents.detect("Analyze ICICI", lookup, False)
    assert r.symbols == [] and r.clarify and "ICICIBANK" in r.clarify
    # a clear symbol next to an ambiguous word: no question
    assert intents.detect("Analyze TCS vs Tata", lookup, False).clarify is None


def test_lowercase_words_are_not_companies() -> None:
    assert intents.detect("explain beta", lookup, False).symbols == []
    assert intents.detect("Explain Beta", lookup, False).symbols == ["BETA"]


def test_apply_guess_resolves_names_itself() -> None:
    base = intents.detect("hmm thoughts on that infosys thing", lookup, False)
    guess = intents.IntentGuess(
        intent="stock_analysis", horizon=None, company_names=["Infosys", "Made Up Corp"]
    )
    r = intents.apply_guess(base, guess, lookup)
    assert (r.intent, r.symbols, r.source) == ("stock_analysis", ["INFY"], "llm")


def test_execution_detector() -> None:
    assert intents.is_execution_request("please execute the trade now")
    assert not intents.is_execution_request("what is an order book")
