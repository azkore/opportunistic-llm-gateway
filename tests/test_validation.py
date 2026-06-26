import json

import pytest
from fastapi import HTTPException

from opportunistic_llm_gateway.config import AppConfig, LimitsConfig
from opportunistic_llm_gateway.validation import validate_and_transform_body


def test_injects_default_max_tokens_for_completions_when_missing() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "prompt": "hello"}).encode(),
        "/v1/completions",
        config,
    )

    assert json.loads(body)["max_tokens"] == 128


def test_injects_default_max_completion_tokens_for_chat_when_missing() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}).encode(),
        "/v1/chat/completions",
        config,
    )

    assert json.loads(body)["max_completion_tokens"] == 128


def test_rejects_max_tokens_above_limit() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128, on_exceed="reject"))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "m", "prompt": "hello", "max_tokens": 129}).encode(),
            "/v1/completions",
            config,
        )

    assert exc_info.value.status_code == 400


def test_rejects_max_completion_tokens_above_limit() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128, on_exceed="reject"))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "m", "messages": [], "max_completion_tokens": 129}).encode(),
            "/v1/chat/completions",
            config,
        )

    assert exc_info.value.status_code == 400


def test_rejects_choice_multipliers_above_limits() -> None:
    config = AppConfig(limits=LimitsConfig(max_choices=1, max_best_of=1, on_exceed="reject"))

    for field in ("n", "best_of"):
        with pytest.raises(HTTPException) as exc_info:
            validate_and_transform_body(
                json.dumps({"model": "m", "prompt": "hello", field: 2}).encode(),
                "/v1/completions",
                config,
            )
        assert exc_info.value.status_code == 400


def test_clamps_max_tokens_when_configured() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128, on_exceed="clamp"))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "prompt": "hello", "max_tokens": 129}).encode(),
        "/v1/completions",
        config,
    )

    assert json.loads(body)["max_tokens"] == 128


def test_clamps_output_multipliers_when_configured() -> None:
    config = AppConfig(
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
    config = AppConfig(limits=LimitsConfig(allowed_models=["allowed"]))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "other", "prompt": "hello"}).encode(),
            "/v1/completions",
            config,
        )

    assert exc_info.value.status_code == 400
