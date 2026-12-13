"""LLM provider layer for the advisor chat: one interface, the Claude adapter, a scripted fake for tests."""

from __future__ import annotations

from retcom.config import Settings
from retcom.llm.pricing import Price
from retcom.llm.provider import LLMError, LLMProvider


def advisor_price(settings: Settings) -> Price:
    return Price(
        input=settings.advisor_usd_per_mtok_in,
        output=settings.advisor_usd_per_mtok_out,
        cache_read=settings.advisor_usd_per_mtok_cache_read,
        cache_write=settings.advisor_usd_per_mtok_cache_write,
    )


def advisor_provider(settings: Settings) -> LLMProvider:
    """The configured provider. Raises ``LLMError('not_configured')`` when no key is set."""
    from retcom.llm.anthropic_provider import AnthropicProvider

    key = settings.anthropic_api_key
    if key is None or not key.get_secret_value():
        raise LLMError("not_configured")
    return AnthropicProvider(
        key.get_secret_value(), settings.advisor_model, float(settings.advisor_turn_timeout_s)
    )
