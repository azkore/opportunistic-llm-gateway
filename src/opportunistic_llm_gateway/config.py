from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Operator = Literal["==", "!=", "<", "<=", ">", ">="]
Reducer = Literal["max", "min", "sum", "first"]
LimitMode = Literal["reject", "clamp"]


class StrictBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerConfig(StrictBaseModel):
    host: str = "0.0.0.0"
    port: int = 8080


class UpstreamConfig(StrictBaseModel):
    base_url: str = "http://127.0.0.1:8000"
    timeout_s: float | None = 600.0
    api_key: str | None = None


class GateRule(StrictBaseModel):
    name: str | None = None
    metric: str
    op: Operator
    value: float


class MetricsConfig(StrictBaseModel):
    url: str = "http://127.0.0.1:8000/metrics"
    poll_interval_s: float = 1.0
    timeout_s: float = 2.0
    staleness_timeout_s: float = 5.0
    multi_series: Reducer = "max"
    gates: list[GateRule] = Field(default_factory=list)


class AdmissionConfig(StrictBaseModel):
    max_concurrency: int = 2
    retry_after_s: int = 2


class LimitsConfig(StrictBaseModel):
    max_output_tokens: int | None = 512
    max_choices: int | None = 1
    max_best_of: int | None = 1
    on_exceed: LimitMode = "reject"
    max_body_bytes: int = 1_048_576
    allowed_models: list[str] = Field(default_factory=list)
    allowed_paths: set[str] = Field(
        default_factory=lambda: {"/v1/chat/completions", "/v1/completions"}
    )


class AppConfig(StrictBaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    upstream: UpstreamConfig = Field(default_factory=UpstreamConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    admission: AdmissionConfig = Field(default_factory=AdmissionConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)

    @model_validator(mode="after")
    def require_gate_rules_for_proxy_paths(self) -> "AppConfig":
        if self.limits.allowed_paths and not self.metrics.gates:
            raise ValueError("metrics.gates must contain at least one rule when proxy paths are enabled")
        return self


def load_config() -> AppConfig:
    path = os.getenv("GATEWAY_CONFIG") or os.getenv("CONFIG_PATH")
    raw: dict = {}
    if path:
        raw = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(raw, dict):
            raise ValueError("configuration file must contain a YAML object")
    config = AppConfig.model_validate(raw)
    apply_env_overrides(config)
    return config


def apply_env_overrides(config: AppConfig) -> None:
    if value := os.getenv("UPSTREAM_BASE_URL"):
        config.upstream.base_url = value
    if value := os.getenv("UPSTREAM_API_KEY"):
        config.upstream.api_key = value
    if value := os.getenv("METRICS_URL"):
        config.metrics.url = value


@lru_cache
def get_config() -> AppConfig:
    return load_config()
