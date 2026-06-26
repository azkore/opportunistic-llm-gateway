import json

import pytest
from fastapi import HTTPException

from opportunistic_llm_gateway.config import AppConfig, LimitsConfig
from opportunistic_llm_gateway.validation import validate_and_transform_body


def test_injects_default_max_tokens_when_missing() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128))

    body = validate_and_transform_body(
        json.dumps({"model": "m", "prompt": "hello"}).encode(),
        "/v1/completions",
        config,
    )

    assert json.loads(body)["max_tokens"] == 128


def test_rejects_max_tokens_above_limit() -> None:
    config = AppConfig(limits=LimitsConfig(max_output_tokens=128, on_exceed="reject"))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "m", "prompt": "hello", "max_tokens": 129}).encode(),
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


def test_rejects_model_outside_allowlist() -> None:
    config = AppConfig(limits=LimitsConfig(allowed_models=["allowed"]))

    with pytest.raises(HTTPException) as exc_info:
        validate_and_transform_body(
            json.dumps({"model": "other", "prompt": "hello"}).encode(),
            "/v1/completions",
            config,
        )

    assert exc_info.value.status_code == 400
