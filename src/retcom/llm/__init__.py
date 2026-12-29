"""LLM provider layer for the advisor chat: one interface, the OpenRouter adapter, a scripted fake
for tests. Key, model list, daily budget and call log are shared with research sessions and live in
``retcom_market.llm`` (OPENROUTER_API_KEY from the environment or ``stock-market/.env``)."""

from __future__ import annotations

from functools import lru_cache

from retcom_market.llm.router import ModelRouter

from retcom.db import get_engine
from retcom.llm.provider import LLMProvider


@lru_cache(maxsize=1)
def model_router() -> ModelRouter:
    """One per process: it caches the provider's model list."""
    return ModelRouter(get_engine())


def configured() -> bool:
    return model_router().client.configured


def chat_model() -> str:
    """The chat's first-choice model (another one may answer when it is busy)."""
    return model_router().cfg.roles["chat"].models[0]


def advisor_provider() -> LLMProvider:
    """The provider for one chat turn. Raises ``LLMError('not_configured')`` when no key is set."""
    from retcom.llm.openrouter_provider import OpenRouterProvider

    return OpenRouterProvider(model_router())
