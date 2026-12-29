from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    # Paper-trading only (prompt §24). Any other TRADING_MODE value fails settings validation, so
    # the API, the paper engine and every worker refuse to start. There is no live-order code.
    trading_mode: Literal["paper"] = "paper"
    database_url: str
    redis_url: str = ""
    # HS256 key for access tokens; >= 32 random bytes. Required by the auth endpoints.
    jwt_secret: SecretStr | None = None
    cookie_secure: bool = True
    # Allowed WebSocket/browser origins default to the CORS allowlist.
    cors_origins: Annotated[list[str], NoDecode] = []
    # Advisor chat (orchestrated, tools). The AI writer goes through OpenRouter: its key
    # (OPENROUTER_API_KEY), models and daily request limit belong to retcom_market.llm.
    advisor_effort: Literal["low", "medium", "high"] = "medium"
    advisor_intent_effort: Literal["low", "medium", "high"] = "low"
    advisor_max_tokens: int = Field(default=8000, ge=1024, le=64000)
    advisor_max_iterations: int = Field(default=3, ge=1, le=20)
    advisor_turn_timeout_s: int = Field(default=120, ge=10, le=600)
    advisor_per_minute: int = Field(default=6, ge=1)
    advisor_daily_limit: int = Field(default=50, ge=1)
    advisor_monthly_usd_cap: Decimal = Decimal(30)
    # stock-market data dir holding fundamentals_hist.json (e.g. ~/Documents/Retcom/stock-market/data).
    # Unset = fundamentals and the long-term screen report "not available".
    advisor_md_data_dir: Path | None = None
    # Knowledge search through Qdrant (QDRANT_URL / QDRANT_API_KEY are read by retcom_market.rag).
    advisor_rag_enabled: bool = True
    # Web Push (VAPID P-256). Private key: base64url raw 32 bytes; public: base64url uncompressed point.
    # Unset = push shows "not configured". `python -m retcom.devenv` generates a pair.
    vapid_private_key: SecretStr | None = None
    vapid_public_key: str = ""
    vapid_subject: str = "mailto:retcom-push@example.invalid"

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
