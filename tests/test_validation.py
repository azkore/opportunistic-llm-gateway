import json

import pytest
from fastapi import HTTPException

from opportunistic_llm_gateway.config import AppConfig, GateRule, LimitsConfig, MetricsConfig
from opportunistic_llm_gateway.validation import validate_and_transform_body


def app_config(*, limits: LimitsConfig) -> AppConfig:
    return AppConfig(
        metrics=MetricsConfig(gates=[GateRule(metric="backend_ready", op="==", value=1)]),
        limits=limits,
    )


def test_injects_default_max_tokens_for_completions_when_missing() -> None:
    config = app_config(limits=LimitsConfig(max_output_tokens=128))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "prompt": "hello"}).encode(),
        "/v1/completions",
        config,
    )

    assert json.loads(body)["max_tokens"] == 128


def test_injects_default_max_completion_tokens_for_chat_when_missing() -> None:
    config = app_config(limits=LimitsConfig(max_output_tokens=128))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}).encode(),
        "/v1/chat/completions",
        config,
    )

    assert json.loads(body)["max_completion_tokens"] == 128


def test_rejects_max_tokens_above_limit() -> None:
    config = app_config(limits=LimitsConfig(max_output_tokens=128, on_exceed="reject"))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "m", "prompt": "hello", "max_tokens": 129}).encode(),
            "/v1/completions",
            config,
        )

    assert exc_info.value.status_code == 400


def test_rejects_max_completion_tokens_above_limit() -> None:
    config = app_config(limits=LimitsConfig(max_output_tokens=128, on_exceed="reject"))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "m", "messages": [], "max_completion_tokens": 129}).encode(),
            "/v1/chat/completions",
            config,
        )

    assert exc_info.value.status_code == 400


def test_rejects_choice_multipliers_above_limits() -> None:
    config = app_config(limits=LimitsConfig(max_choices=1, max_best_of=1, on_exceed="reject"))

    for field in ("n", "best_of"):
        with pytest.raises(HTTPException) as exc_info:
            validate_and_transform_body(
                json.dumps({"model": "m", "prompt": "hello", field: 2}).encode(),
                "/v1/completions",
                config,
            )
        assert exc_info.value.status_code == 400


def test_clamps_max_tokens_when_configured() -> None:
    config = app_config(limits=LimitsConfig(max_output_tokens=128, on_exceed="clamp"))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "prompt": "hello", "max_tokens": 129}).encode(),
        "/v1/completions",
        config,
    )

    assert json.loads(body)["max_tokens"] == 128


def test_clamps_output_multipliers_when_configured() -> None:
    config = app_config(
        limits=LimitsConfig(
            max_output_tokens=128,
            max_choices=1,
            max_best_of=1,
            on_exceed="clamp",
        )
    )

    body = validate_and_transform_body(
        json.dumps(
            {
                "model": "m",
                "prompt": "hello",
                "max_completion_tokens": 129,
                "n": 3,
                "best_of": 4,
            }
        ).encode(),
        "/v1/completions",
        config,
    )

    payload = json.loads(body)
    assert payload["max_completion_tokens"] == 128
    assert payload["n"] == 1
    assert payload["best_of"] == 1


def test_rejects_model_outside_allowlist() -> None:
    config = app_config(limits=LimitsConfig(allowed_models=["allowed"]))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "other", "prompt": "hello"}).encode(),
            "/v1/completions",
            config,
        )

    assert exc_info.value.status_code == 400


def test_null_output_limit_fields_are_treated_as_omitted() -> None:
    config = app_config(limits=LimitsConfig(max_output_tokens=128, max_choices=1, max_best_of=1))

    body = validate_and_transform_body(
        json.dumps(
            {
                "model": "m",
                "messages": [],
                "max_tokens": None,
                "max_completion_tokens": None,
                "n": None,
                "best_of": None,
            }
        ).encode(),
        "/v1/chat/completions",
        config,
    )

    payload = json.loads(body)
    assert payload["max_completion_tokens"] == 128
    assert "max_tokens" not in payload
    assert "n" not in payload
    assert "best_of" not in payload
