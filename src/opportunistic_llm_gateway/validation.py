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

    maybe_limit_output_tokens(payload, config)
    return json.dumps(payload, separators=(",", ":")).encode()


def maybe_limit_output_tokens(payload: dict[str, Any], config: AppConfig) -> None:
    limit = config.limits.max_output_tokens
    if limit is None:
        return

    raw = payload.get("max_tokens")
    if raw is None:
        payload["max_tokens"] = limit
        return
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise HTTPException(status_code=400, detail="max_tokens must be an integer")
    if raw <= limit:
        return
    if config.limits.on_exceed == "clamp":
        payload["max_tokens"] = limit
        return
    raise HTTPException(
        status_code=400,
        detail=f"max_tokens exceeds configured limit {limit}",
    )
