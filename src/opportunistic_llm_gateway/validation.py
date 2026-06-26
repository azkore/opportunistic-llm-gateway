from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException

from .config import AppConfig


def validate_and_transform_body(body: bytes, path: str, config: AppConfig) -> bytes:
    if len(body) > config.limits.max_body_bytes:
        raise HTTPException(status_code=413, detail="request body too large")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="request body must be JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")

    if config.limits.allowed_models and payload.get("model") not in config.limits.allowed_models:
        raise HTTPException(
            status_code=400,
            detail="model is not allowed by gateway configuration",
        )

    maybe_limit_output(payload, path, config)
    return json.dumps(payload, separators=(",", ":")).encode()


def maybe_limit_output(payload: dict[str, Any], path: str, config: AppConfig) -> None:
    limit = config.limits.max_output_tokens
    if limit is not None:
        for field in ("max_tokens", "max_completion_tokens"):
            cap_integer_field(payload, field, limit, config)
        inject_default_output_limit(payload, path, limit)

    if config.limits.max_choices is not None:
        cap_integer_field(payload, "n", config.limits.max_choices, config)

    if config.limits.max_best_of is not None:
        cap_integer_field(payload, "best_of", config.limits.max_best_of, config)


def inject_default_output_limit(payload: dict[str, Any], path: str, limit: int) -> None:
    if "max_tokens" in payload or "max_completion_tokens" in payload:
        return
    if path == "/v1/chat/completions":
        payload["max_completion_tokens"] = limit
    elif path == "/v1/completions":
        payload["max_tokens"] = limit


def cap_integer_field(
    payload: dict[str, Any],
    field: str,
    limit: int,
    config: AppConfig,
) -> None:
    raw = payload.get(field)
    if raw is None:
        return
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise HTTPException(status_code=400, detail=f"{field} must be an integer")
    if raw <= limit:
        return
    if config.limits.on_exceed == "clamp":
        payload[field] = limit
        return
    raise HTTPException(status_code=400, detail=f"{field} exceeds configured limit {limit}")
