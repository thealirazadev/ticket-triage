"""The one provider integration: a sync httpx call to a chat-completions-style
LLM provider API, with explicit timeouts, bounded retries with backoff, a
process-wide circuit breaker, and one llm_calls row per call.

The provider is configuration (LLM_BASE_URL, LLM_MODEL), not code. Nothing here
parses triage output; that is the classifier's job. This module only decides
whether a call succeeded at the HTTP level and records its cost/latency.
"""

import json
import logging
import math
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from uuid import uuid4

import httpx
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import LlmCall

log = logging.getLogger("app.llm")

# 4xx statuses other than 429 are the caller's fault; retrying wastes money.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class ProviderError(Exception):
    """A provider call failed at the HTTP level after exhausting retries."""

    def __init__(self, outcome: str, detail: str = ""):
        super().__init__(detail or outcome)
        self.outcome = outcome  # "timeout" or "api_error"


class _MalformedBody(ValueError):
    """A 200 response whose JSON does not have the chat-completions shape."""


class CircuitOpenError(Exception):
    """The breaker is open; no provider call was made."""


@dataclass
class LlmResult:
    content: str
    input_tokens: int | None
    output_tokens: int | None
    call: LlmCall


class CircuitBreaker:
    """In-memory consecutive-failure breaker. State is deliberately ephemeral:
    a restart resets it, worst case one early trial call."""

    def __init__(self, threshold: int, cooldown_seconds: float):
        self._threshold = threshold
        self._cooldown = cooldown_seconds
        self._consecutive_failures = 0
        self._open_until = 0.0

    def allow(self) -> bool:
        """Return True if a call may proceed. After cooldown, allows one trial."""
        if self._open_until and time.monotonic() < self._open_until:
            return False
        return True

    @property
    def state(self) -> str:
        """Report the breaker state for observability: "open" while tripped,
        "half_open" once the cooldown has elapsed (the next call is a trial), and
        "closed" when healthy."""
        if self._open_until and time.monotonic() < self._open_until:
            return "open"
        if self._open_until:
            return "half_open"
        return "closed"

    def record_success(self) -> None:
        if self._open_until:
            log.warning("circuit closed", extra={"circuit_state": "closed"})
        self._consecutive_failures = 0
        self._open_until = 0.0

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._threshold:
            self._open_until = time.monotonic() + self._cooldown
            log.warning(
                "circuit opened",
                extra={"circuit_state": "open", "circuit_failures": self._consecutive_failures},
            )


class LlmClient:
    """Synchronous provider client. One instance is shared by the worker so the
    breaker state and connection pool persist across tickets. Tests and the eval
    fixtures mode inject a transport."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self._settings = settings
        self._breaker = CircuitBreaker(
            settings.circuit_failure_threshold, settings.circuit_cooldown_seconds
        )
        timeout = httpx.Timeout(settings.llm_timeout_seconds, connect=5.0)
        headers = {"Content-Type": "application/json"}
        if settings.llm_api_key:
            headers["Authorization"] = f"Bearer {settings.llm_api_key}"
        self._client = httpx.Client(
            base_url=settings.llm_base_url or "http://provider.invalid",
            timeout=timeout,
            headers=headers,
            transport=transport,
        )

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    def close(self) -> None:
        self._client.close()

    def _cost(self, input_tokens: int | None, output_tokens: int | None) -> float:
        cost = 0.0
        if input_tokens:
            cost += input_tokens / 1_000_000 * self._settings.llm_price_input_per_mtok
        if output_tokens:
            cost += output_tokens / 1_000_000 * self._settings.llm_price_output_per_mtok
        return round(cost, 6)

    def _output_cap(self) -> dict[str, int]:
        """The request field that caps generated tokens, or nothing when the cap
        is disabled or the provider takes no such field."""
        param = self._settings.llm_max_tokens_param
        limit = self._settings.llm_max_output_tokens
        if param == "none" or limit <= 0:
            return {}
        return {param: limit}

    def complete(
        self,
        db: Session,
        messages: list[dict],
        purpose: str,
        ticket_id: str | None = None,
    ) -> LlmResult:
        """Call the provider once (with internal retries) and record one
        llm_calls row. Raises CircuitOpenError when the breaker is open, or
        ProviderError on final HTTP failure."""
        if not self._breaker.allow():
            raise CircuitOpenError()

        payload = {
            "model": self._settings.llm_model,
            "messages": messages,
            "temperature": 0,
        }
        payload.update(self._output_cap())
        started = time.monotonic()
        outcome, content, usage, detail = self._attempt_with_retries(payload)
        latency_ms = int((time.monotonic() - started) * 1000)

        input_tokens = _token_count(usage, "prompt_tokens")
        output_tokens = _token_count(usage, "completion_tokens")
        call = LlmCall(
            id=uuid4().hex,
            ticket_id=ticket_id,
            purpose=purpose,
            model=self._settings.llm_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=self._cost(input_tokens, output_tokens),
            latency_ms=latency_ms,
            outcome=outcome,
        )
        db.add(call)
        db.flush()

        if outcome != "ok":
            self._breaker.record_failure()
            log.warning(
                "provider call failed",
                extra={"llm_outcome": outcome, "ticket_id": ticket_id, "llm_purpose": purpose},
            )
            raise ProviderError(outcome, detail)

        self._breaker.record_success()
        # Providers usually return message.content as a string, but some return
        # null or a list of content parts. Normalize to text so the classifier's
        # parse path treats an unexpected shape as a parse failure rather than
        # crashing on a non-string value.
        if isinstance(content, str):
            text = content
        elif content is None:
            text = ""
        else:
            text = str(content)
        return LlmResult(
            content=text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            call=call,
        )

    def _attempt_with_retries(self, payload: dict) -> tuple[str, str | None, dict | None, str]:
        """Return (outcome, content, usage, detail). outcome is ok/timeout/api_error."""
        attempts = self._settings.llm_max_retries + 1
        last_outcome = "api_error"
        last_detail = ""
        for attempt in range(attempts):
            try:
                response = self._client.post("/chat/completions", json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_outcome, last_detail = "timeout", type(exc).__name__
                if attempt < attempts - 1:
                    self._sleep_backoff(attempt)
                    continue
                return last_outcome, None, None, last_detail

            if response.status_code == 200:
                try:
                    content, usage = self._extract(response)
                except (
                    json.JSONDecodeError,
                    UnicodeDecodeError,
                    RecursionError,
                    _MalformedBody,
                ) as exc:
                    # A 200 whose body is not decodable JSON, or is JSON of the wrong
                    # shape, is a broken provider response, not triage data. Record it
                    # as a failure so cost and outcome are accounted for and the breaker
                    # can trip, instead of letting an unhandled error escape the client.
                    last_outcome = "api_error"
                    last_detail = f"malformed body: {type(exc).__name__}"
                    if attempt < attempts - 1:
                        self._sleep_backoff(attempt)
                        continue
                    return last_outcome, None, None, last_detail
                return "ok", content, usage, ""

            last_outcome = "timeout" if response.status_code in {408} else "api_error"
            last_detail = f"status={response.status_code}"
            if response.status_code in _RETRYABLE_STATUS and attempt < attempts - 1:
                retry_after = retry_after_seconds(response)
                if (
                    retry_after is not None
                    and retry_after > self._settings.llm_max_retry_after_seconds
                ):
                    # The provider says it will refuse calls for longer than we are
                    # willing to block the worker. Retrying sooner would only earn
                    # another rejection, so fail now and let the breaker count it.
                    log.warning(
                        "provider retry-after exceeds cap",
                        extra={"status_code": response.status_code, "retry_after_s": retry_after},
                    )
                    return last_outcome, None, None, f"{last_detail} retry_after={retry_after:g}s"
                self._sleep_backoff(attempt, retry_after)
                continue
            return last_outcome, None, None, last_detail
        return last_outcome, None, None, last_detail

    @staticmethod
    def _extract(response: httpx.Response) -> tuple[str | None, dict | None]:
        data = response.json()
        if not isinstance(data, dict):
            raise _MalformedBody("body is not a JSON object")
        content = None
        choices = data.get("choices") or []
        if not isinstance(choices, list):
            raise _MalformedBody("choices is not a list")
        if choices:
            choice = choices[0] if isinstance(choices[0], dict) else {}
            message = choice.get("message") or {}
            content = message.get("content") if isinstance(message, dict) else None
        usage = data.get("usage")
        return content, usage if isinstance(usage, dict) else None

    @staticmethod
    def _sleep_backoff(attempt: int, retry_after: float | None = None) -> None:
        # A server-specified Retry-After wins over the local schedule: retrying
        # before it only burns an attempt on a guaranteed rejection. Otherwise
        # roughly 0.5s then 2s. Jitter in both cases, so workers that were
        # throttled together do not retry in lockstep.
        base = retry_after if retry_after is not None else 0.5 * (4**attempt)
        time.sleep(base + random.uniform(0, 0.25))


def retry_after_seconds(response: httpx.Response) -> float | None:
    """Return how long the provider asked us to wait, or None if it did not say.

    Reads ``retry-after-ms`` (sent by several chat-completions providers) and the
    standard ``Retry-After`` header, which is either delay-seconds or an HTTP
    date. Unparseable, negative, or non-finite values are ignored; a date in the
    past means "retry now" (0.0).
    """
    millis = response.headers.get("retry-after-ms")
    if millis is not None:
        seconds = _finite_non_negative(millis)
        if seconds is not None:
            return seconds / 1000

    value = response.headers.get("retry-after")
    if value is None:
        return None
    seconds = _finite_non_negative(value)
    if seconds is not None:
        return seconds
    try:
        when = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def _token_count(usage: dict | None, key: str) -> int | None:
    """A usage count, or None when absent or not a non-negative integer.

    A count sent as a string or a bool would otherwise break the cost math and
    escape the client as an unhandled error, losing the call's llm_calls row."""
    value = usage.get(key) if usage else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _finite_non_negative(raw: str) -> float | None:
    try:
        number = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number
