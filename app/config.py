from datetime import timedelta
from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Process configuration from environment variables (and .env when run on the host)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_pool_timeout_s: float = 5.0
    # Bounded waits: a request never queues forever behind a held wallet lock.
    db_lock_timeout_ms: int = 5_000
    db_statement_timeout_ms: int = 15_000
    # Retries of a whole transaction on 40P01 (deadlock) / 40001 (serialization failure).
    tx_retry_attempts: int = 3

    stripe_api_key: SecretStr
    stripe_webhook_secret: SecretStr
    # None -> api.stripe.com; otherwise the local mock.
    stripe_api_base: str | None = None
    stripe_timeout_s: float = 10.0
    # Stripe keeps idempotency keys for at least 24 hours; recreate only inside this window.
    stripe_idempotency_window: timedelta = timedelta(hours=24)

    jwt_secret: SecretStr
    jwt_audience: str = "wallet"
    service_token: SecretStr

    page_size_default: int = Field(default=50, ge=1)
    page_size_max: int = Field(default=200, ge=1)

    @field_validator("jwt_secret")
    @classmethod
    def _jwt_secret_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode()) < 32:
            raise ValueError("JWT_SECRET must be at least 32 bytes for HS256")
        return value

    @field_validator("stripe_api_base", mode="before")
    @classmethod
    def _empty_base_means_stripe(cls, value: object) -> object:
        return None if value == "" else value


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
