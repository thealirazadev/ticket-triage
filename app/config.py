"""Application settings, read once from the environment at startup."""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-driven configuration. Field names mirror the UPPER_SNAKE env vars."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM provider API
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model: str = ""
    # Bounds below refuse values that cannot work rather than misbehaving quietly:
    # a negative retry count made no provider call at all, a zero poll interval
    # spun on the database, and a zero claim TTL let two workers triage one ticket.
    llm_timeout_seconds: float = Field(default=30.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0)
    # Longest provider-requested Retry-After the client will sleep through before
    # retrying; a longer one fails the call at once.
    llm_max_retry_after_seconds: float = Field(default=30.0, ge=0)
    llm_price_input_per_mtok: float = Field(default=0.0, ge=0)
    llm_price_output_per_mtok: float = Field(default=0.0, ge=0)
    # Hard cap on tokens the provider may generate per call, so a runaway answer
    # cannot run up cost or latency. 0 sends no cap. LLM_MAX_TOKENS_PARAM is the
    # request field the provider reads it from: max_tokens is the widely accepted
    # chat-completions name, max_completion_tokens is required by providers that
    # reject max_tokens, and none omits the field for providers that accept neither.
    llm_max_output_tokens: int = Field(default=1024, ge=0)
    llm_max_tokens_param: Literal["max_tokens", "max_completion_tokens", "none"] = "max_tokens"

    # Storage
    database_url: str = "sqlite:///./data/tickets.db"

    # Optional auth
    api_key: str = ""

    # Routing / worker
    default_queue: str = "general"
    worker_enabled: bool = True
    worker_poll_seconds: float = Field(default=2.0, gt=0)
    # How long a worker's claim on a ticket is honoured before another worker may
    # retake it. Must comfortably exceed the worst-case classify + repair time.
    worker_claim_ttl_seconds: float = Field(default=300.0, gt=0)
    # How many times one ticket may be claimed for triage. A ticket whose result
    # cannot be saved (a database error on the final write) would otherwise be
    # re-run, with new provider calls, every claim TTL forever. The claim after
    # the last attempt moves it to needs_human with triage_error
    # attempts_exhausted instead. 0 disables the cap.
    worker_max_claim_attempts: int = Field(default=3, ge=0)

    # Circuit breaker
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_cooldown_seconds: float = Field(default=60.0, ge=0)

    # Evals
    # NaN compares false against every drop, which would pass any regression.
    eval_regression_threshold: float = Field(default=0.02, ge=0)

    # Logging
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, constructed once and cached."""
    return Settings()
