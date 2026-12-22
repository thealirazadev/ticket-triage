"""Provider calls carry a cap on generated tokens, in the field the provider reads."""

import json

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.llm_client import LlmClient
from tests.conftest import chat_response, triage_json

MESSAGES = [{"role": "user", "content": "hi"}]


def _sent_payload(db, settings: Settings, **overrides) -> dict:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=chat_response(triage_json()))

    client = LlmClient(
        settings.model_copy(update=overrides), transport=httpx.MockTransport(handler)
    )
    try:
        client.complete(db, MESSAGES, purpose="classify")
    finally:
        client.close()
    return captured


def test_default_cap_is_sent_as_max_tokens(db, settings):
    payload = _sent_payload(db, settings)

    assert payload["max_tokens"] == 1024
    assert "max_completion_tokens" not in payload


def test_cap_can_use_max_completion_tokens(db, settings):
    payload = _sent_payload(
        db, settings, llm_max_tokens_param="max_completion_tokens", llm_max_output_tokens=300
    )

    assert payload["max_completion_tokens"] == 300
    assert "max_tokens" not in payload


@pytest.mark.parametrize(
    "overrides",
    [
        {"llm_max_tokens_param": "none"},
        {"llm_max_output_tokens": 0},
    ],
)
def test_cap_is_omitted_when_disabled(db, settings, overrides):
    payload = _sent_payload(db, settings, **overrides)

    assert "max_tokens" not in payload
    assert "max_completion_tokens" not in payload
    assert payload["model"] == "test-model"


def test_cap_settings_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "512")
    monkeypatch.setenv("LLM_MAX_TOKENS_PARAM", "max_completion_tokens")

    settings = Settings(_env_file=None)

    assert settings.llm_max_output_tokens == 512
    assert settings.llm_max_tokens_param == "max_completion_tokens"


@pytest.mark.parametrize(
    ("name", "value"),
    [("LLM_MAX_OUTPUT_TOKENS", "-1"), ("LLM_MAX_TOKENS_PARAM", "max_output_tokens")],
)
def test_invalid_cap_settings_are_rejected_at_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LLM_TIMEOUT_SECONDS", "0"),
        ("LLM_MAX_RETRIES", "-1"),
        ("LLM_MAX_RETRY_AFTER_SECONDS", "-5"),
        ("LLM_PRICE_INPUT_PER_MTOK", "-1"),
        ("LLM_PRICE_OUTPUT_PER_MTOK", "nan"),
        ("WORKER_POLL_SECONDS", "0"),
        ("WORKER_CLAIM_TTL_SECONDS", "0"),
        ("CIRCUIT_FAILURE_THRESHOLD", "0"),
        ("CIRCUIT_COOLDOWN_SECONDS", "-1"),
        ("EVAL_REGRESSION_THRESHOLD", "nan"),
        ("EVAL_REGRESSION_THRESHOLD", "-0.1"),
    ],
)
def test_settings_that_cannot_work_are_rejected_at_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
