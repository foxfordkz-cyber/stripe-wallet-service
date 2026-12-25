from datetime import timedelta
from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Publicly known defaults from docker-compose.yml / .env.example: fine with the local mock only.
DEV_PLACEHOLDERS = frozenset({
    "whsec_dev_only",
    "dev-only-jwt-secret-change-me-0123456789",
    "dev-only-service-token",
})


class Settings(BaseSettings):
    """Process configuration from environment variables (and .env when run on the host)."""

    # hide_input_in_errors: a startup validation error must not print secret values.
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True)

    database_url: str
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_pool_timeout_s: float = 5.0
    # Bounded waits: a request never queues forever behind a held wallet lock.
    db_lock_timeout_ms: int = 5_000
    db_statement_timeout_ms: int = 15_000
    # PostgreSQL ends a transaction that holds its locks and sends nothing. The code never waits inside one, so
    # this is a frozen process or a lost network, and the wallet would stay locked until TCP gives up.
    db_idle_in_transaction_timeout_ms: int = 10_000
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

    # The worker (docs/architecture.md, section 4). How often it looks at Stripe is an option of its command.
    # One attempt has 80% of the lease. After a worker was killed, its task waits until the lease ends.
    worker_lease_s: float = Field(default=120.0, gt=0)
    # The pause doubles after every failed attempt. The defaults try for more than 24 hours: a longer outage of
    # Stripe is rare, and a top-up without a PaymentIntent closes itself after stripe_idempotency_window.
    worker_max_attempts: int = Field(default=30, ge=1)
    worker_retry_base_s: float = Field(default=60.0, gt=0)
    worker_retry_max_s: float = Field(default=3600.0, gt=0)
    # How long an idle worker waits before it looks into the queue again.
    worker_poll_s: float = Field(default=2.0, gt=0)
    # After SIGTERM: time for the attempt that is running. Longer than one request to Stripe, shorter than the
    # stop_grace_period in docker-compose.yml.
    worker_stop_timeout_s: float = Field(default=15.0, ge=0)

    page_size_default: int = Field(default=50, ge=1)
    page_size_max: int = Field(default=200, ge=1)

    @field_validator("jwt_secret")
    @classmethod
    def _jwt_secret_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode()) < 32:
            raise ValueError("JWT_SECRET must be at least 32 bytes for HS256")
        return value

    @field_validator("stripe_webhook_secret", "service_token")
    @classmethod
    def _not_empty(cls, value: SecretStr) -> SecretStr:
        # An empty webhook secret makes signatures forgeable by anyone.
        if not value.get_secret_value().strip():
            raise ValueError("must not be empty")
        return value

    @model_validator(mode="after")
    def _no_dev_secrets_with_real_stripe(self) -> "Settings":
        if self.stripe_api_base is None:
            leaked = [
                name.upper()
                for name in ("stripe_webhook_secret", "jwt_secret", "service_token")
                if getattr(self, name).get_secret_value() in DEV_PLACEHOLDERS
            ]
            if leaked:
                raise ValueError(f"dev-only placeholder values cannot be used with real Stripe: {', '.join(leaked)}")
        return self

    @field_validator("stripe_api_base", mode="before")
    @classmethod
    def _empty_base_means_stripe(cls, value: object) -> object:
        return None if value == "" else value


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
