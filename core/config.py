"""Process configuration and boot-time logging.

Two responsibilities, both of which happen exactly once per process:

1. :class:`Settings` — every knob the platform reads, loaded from the environment
   and **validated at import of the settings singleton, not at first use**. A
   misconfigured process must die on the launch pad, not on a user's first turn.
   SEC: there is no default for any secret, and a weak ``JWT_SECRET`` is a hard
   startup failure (SRS §13.1) — the old stack's default-secret fallback is the
   single defect this file exists to make impossible.

2. :func:`configure_logging` — structured JSON logs with an unconditional
   redaction pass. Transcripts, OTPs, tokens and PII never reach a log sink
   (SRS §8.4 / OBS-01 / PRIV-04). Redaction is a *filter*, not a convention, so
   forgetting to redact at a call site cannot leak.

Nothing here performs I/O or opens a connection.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.security import redact

# Secrets that exist in the wild in the old repos, in tutorials, or in .env
# templates. Any of these in production is equivalent to no secret at all.
_BANNED_SECRETS = frozenset(
    {
        "secret",
        "changeme",
        "change-me",
        "your-secret-key",
        "your_secret_key",
        "jwt-secret",
        "jwt_secret_key",
        "supersecret",
        "abhee",
        "abhee-dev",
        "dev",
        "test",
        "password",
    }
)

_MIN_SECRET_LEN = 32
_MIN_SECRET_ALPHABET = 8


class Settings(BaseSettings):
    """Validated process configuration. Construct once via :func:`settings`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # ── identity of this process ──────────────────────────────────────────────
    app_env: Literal["development", "staging", "production"] = "development"
    service_name: str = "gateway-api"
    log_level: str = "INFO"

    # ── auth (SEC-01..05) ─────────────────────────────────────────────────────
    jwt_secret: SecretStr
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    # Empty means "do not enforce". Enforcing both is strongly recommended in
    # production and is checked by the model validator below.
    jwt_issuer: str = ""
    jwt_audience: str = ""
    jwt_leeway_seconds: int = Field(default=10, ge=0, le=120)

    # ── Redis: bounded working state + locks + counters (SRS §8.3) ────────────
    redis_url: str = "redis://localhost:6379/0"
    redis_max_connections: int = Field(default=64, ge=4, le=1024)
    redis_timeout_seconds: float = Field(default=1.5, gt=0, le=10)

    # ── Mongo: the durable ledger and the correctness floor (SRS §8.1-8.2) ────
    mongo_uri: SecretStr = SecretStr("mongodb://localhost:27017")
    mongo_db: str = "abhee"
    mongo_timeout_ms: int = Field(default=3000, ge=250, le=30_000)
    mongo_max_pool_size: int = Field(default=100, ge=4, le=1000)

    # ── bounded-state constants (the O(1)-per-turn invariant, SRS §14) ────────
    recent_turns_cap: int = Field(default=20, ge=4, le=100)
    working_ttl_seconds: int = Field(default=86_400, ge=300)  # 24h, refreshed per turn
    seq_ttl_seconds: int = Field(default=90_000, ge=3600)  # outlives working_ttl
    replay_ttl_seconds: int = Field(default=600, ge=60)  # turn:resp duplicate window
    lock_ttl_seconds: int = Field(default=30, ge=5, le=300)
    turn_retention_days: int = Field(default=90, ge=1)

    # ── rate limits, per (user or ip) per window (SRS §13.1) ──────────────────
    rate_limit_window_seconds: int = Field(default=60, ge=1)
    rate_limit_default: int = Field(default=120, ge=1)
    rate_limit_write: int = Field(default=30, ge=1)

    @field_validator("jwt_secret")
    @classmethod
    def _reject_weak_secret(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if not raw:
            raise ValueError("JWT_SECRET is required and must not be empty")
        if raw.strip().lower() in _BANNED_SECRETS:
            raise ValueError("JWT_SECRET is a known placeholder value; generate a real one")
        if len(raw) < _MIN_SECRET_LEN:
            raise ValueError(f"JWT_SECRET must be at least {_MIN_SECRET_LEN} characters")
        if len(set(raw)) < _MIN_SECRET_ALPHABET:
            raise ValueError("JWT_SECRET has too little entropy; generate a random value")
        return value

    @model_validator(mode="after")
    def _production_hardening(self) -> Settings:
        if self.app_env == "production":
            missing = [
                name
                for name, value in (("JWT_ISSUER", self.jwt_issuer), ("JWT_AUDIENCE", self.jwt_audience))
                if not value
            ]
            if missing:
                raise ValueError(
                    f"{', '.join(missing)} must be set in production so tokens minted for "
                    "another service or environment cannot be replayed here"
                )
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache(maxsize=1)
def settings() -> Settings:
    """The process-wide settings singleton. Raises on invalid configuration."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment


# ── logging ───────────────────────────────────────────────────────────────────

# Fields we deliberately allow through. Anything else attached to a log record
# is dropped rather than serialized, so a future `logger.info(..., extra={...})`
# cannot become an exfiltration path by accident.
_ALLOWED_EXTRA = frozenset(
    {
        "uid_hash",
        "conversation_id",
        "turn_id",
        "action_id",
        "seq",
        "correlation_id",
        "route",
        "status_code",
        "duration_ms",
        "tool",
        "tier",
        "outcome",
        "component",
        "error_type",
        "provider_status",
        "count",
    }
)

_RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


class _JsonRedactingFormatter(logging.Formatter):
    """Emit one JSON object per line, with every string value redacted.

    Redaction is applied to the rendered message *and* to every allowlisted
    extra. There is no opt-out: a call site cannot log a raw transcript even by
    trying, which is the only way this guarantee survives contact with a
    codebase that many people touch.
    """

    def __init__(self, service: str, env: str) -> None:
        super().__init__()
        self._service = service
        self._env = env

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "service": self._service,
            "env": self._env,
            "msg": redact(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED or key not in _ALLOWED_EXTRA:
                continue
            payload[key] = redact(value) if isinstance(value, str) else value
        if record.exc_info:
            # Type and location only. Exception *messages* routinely embed the
            # offending value, which is exactly what must not be logged.
            exc_type = record.exc_info[0]
            payload["error_type"] = exc_type.__name__ if exc_type else "Unknown"
            payload["error_at"] = f"{record.pathname}:{record.lineno}"
        return json.dumps(payload, separators=(",", ":"), default=str)


def configure_logging(cfg: Settings | None = None) -> None:
    """Install the JSON redacting handler as the sole root handler. Idempotent."""
    cfg = cfg or settings()
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonRedactingFormatter(cfg.service_name, cfg.app_env))
    root.addHandler(handler)
    root.setLevel(cfg.log_level.upper())
    # These three are chatty at INFO and their messages can carry URLs with
    # query strings. Nothing of operational value is lost at WARNING.
    for noisy in ("httpx", "pymongo", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def boot(service_name: str | None = None) -> Settings:
    """Validate configuration and install logging. Call once, first thing.

    On failure this writes a single plain-text line to stderr and exits non-zero
    rather than raising a traceback — a traceback here would print the
    environment, which is the one thing that must not be printed.
    """
    if service_name:
        os.environ.setdefault("SERVICE_NAME", service_name)
    try:
        cfg = settings()
    except Exception as exc:  # noqa: BLE001 - configuration is fatal whatever the cause
        print(f"FATAL: invalid configuration: {exc}", file=sys.stderr)
        raise SystemExit(78) from None  # EX_CONFIG
    configure_logging(cfg)
    return cfg


__all__ = ["Settings", "boot", "configure_logging", "settings"]
