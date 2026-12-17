"""Server configuration, read from RINGBRIDGE_* environment variables and an optional .env file."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

_ASYNC_DRIVER = "postgresql+asyncpg://"
_PLAIN_SCHEMES = ("postgresql://", "postgres://", "postgresql+psycopg://", "postgresql+psycopg2://")


def _old(name: str, webhook_suffix: str) -> AliasChoices:
    """An outbox setting, also read from its name before #24 (RINGBRIDGE_WEBHOOK_...)."""
    return AliasChoices(
        f"RINGBRIDGE_{name.upper()}", f"RINGBRIDGE_WEBHOOK_{webhook_suffix.upper()}", name
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RINGBRIDGE_", env_file=".env", extra="ignore", populate_by_name=True
    )

    # repr=False keeps the password out of logs and tracebacks.
    database_url: str = Field(
        default="postgresql://ringbridge:ringbridge@localhost:5435/ringbridge", repr=False
    )
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    log_level: LogLevel = "INFO"
    log_json: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=8088, ge=1, le=65535)
    max_spec_bytes: int = Field(default=1_000_000, ge=1)
    # Shared secret agent workers send as `Authorization: Bearer ...` on /internal routes.
    # Unset disables the internal API. Short-lived per-worker tokens replace it later.
    worker_token: SecretStr | None = None
    worker_token_ttl_s: int = Field(default=900, ge=60, le=86_400)

    # LiveKit: the standard LIVEKIT_* names work too. Defaults match the dev stack.
    livekit_url: str = Field(
        default="ws://localhost:7880",
        validation_alias=AliasChoices("RINGBRIDGE_LIVEKIT_URL", "LIVEKIT_URL", "livekit_url"),
    )
    livekit_api_key: str = Field(
        default="devkey",
        validation_alias=AliasChoices(
            "RINGBRIDGE_LIVEKIT_API_KEY", "LIVEKIT_API_KEY", "livekit_api_key"
        ),
    )
    livekit_api_secret: SecretStr = Field(
        default=SecretStr("devsecret-devsecret-devsecret-devsecret"),
        validation_alias=AliasChoices(
            "RINGBRIDGE_LIVEKIT_API_SECRET", "LIVEKIT_API_SECRET", "livekit_api_secret"
        ),
    )
    # Re-sync LiveKit's SIP trunks with the database at start and this often; 0 turns it off.
    sip_reconcile_interval_s: float = Field(default=300, ge=0)
    # The LiveKit Agents worker name that dispatch rules send calls to.
    agent_name: str = "ringbridge"

    # The outbox (#24, ADR-0010): webhooks, CRM updates and messages after a call. How often due
    # rows are delivered, and the retry policy. An interval of 0 turns the dispatcher loop off
    # (deliveries then wait until it is back on). The RINGBRIDGE_WEBHOOK_* names still work.
    outbox_dispatch_interval_s: float = Field(
        default=5, ge=0, validation_alias=_old("outbox_dispatch_interval_s", "dispatch_interval_s")
    )
    outbox_max_attempts: int = Field(
        default=5, ge=1, le=20, validation_alias=_old("outbox_max_attempts", "max_attempts")
    )
    outbox_timeout_s: float = Field(
        default=10, gt=0, validation_alias=_old("outbox_timeout_s", "timeout_s")
    )
    outbox_backoff_base_s: float = Field(
        default=30, ge=0, validation_alias=_old("outbox_backoff_base_s", "backoff_base_s")
    )
    # Post-call (#23): each finished call's outcome, read from its transcript by the agent's LLM.
    # The run waits `grace` for the last transcript events; an interval of 0 turns the loop off.
    postcall_interval_s: float = Field(default=5, ge=0)
    postcall_grace_s: float = Field(default=10, ge=0)
    postcall_timeout_s: float = Field(default=300, gt=0)
    postcall_max_attempts: int = Field(default=4, ge=1, le=20)
    # Deliver to loopback, private, link-local and other non-public addresses. Off by default
    # (SSRF guard, see ringbridge_server.egress); turn on for a receiver on your own machine.
    webhook_allow_private: bool = False
    # Recordings (#27): any S3-compatible store (ADR-0015). Unset endpoint: recording is off,
    # and calls of agents that ask for it say why on GET /v1/calls/{id}/recording.
    s3_endpoint: str | None = None
    s3_bucket: str = "ringbridge-recordings"
    s3_region: str = "us-east-1"
    s3_access_key: str = ""
    s3_secret_key: SecretStr = SecretStr("")
    s3_path_style: bool = True
    # Where LiveKit Egress reaches the store, if not at s3_endpoint (in Docker: http://s3:8333).
    s3_egress_endpoint: str | None = None
    # Where download links point, if users reach the store elsewhere.
    s3_public_endpoint: str | None = None
    recording_retention_days: int = Field(default=30, ge=1, le=3650)
    recording_url_ttl_s: int = Field(default=900, ge=60, le=604_800)
    recording_sweep_interval_s: float = Field(default=3600, ge=0)

    @property
    def async_database_url(self) -> str:
        """The URL with the asyncpg driver, whatever scheme was configured."""
        return to_async_url(self.database_url)


def to_async_url(url: str) -> str:
    if url.startswith(_ASYNC_DRIVER):
        return url
    for scheme in _PLAIN_SCHEMES:
        if url.startswith(scheme):
            return _ASYNC_DRIVER + url[len(scheme) :]
    raise ValueError("database_url must be a PostgreSQL URL (postgresql://...)")


@lru_cache
def get_settings() -> Settings:
    return Settings()
