import pytest
from pydantic import ValidationError

from opportunistic_llm_gateway.config import AppConfig, GateRule, MetricsConfig


def test_proxy_paths_require_at_least_one_gate_rule() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"metrics": {"gates": []}})


def test_unknown_config_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"metrics": {"gate": []}})


def test_config_accepts_gate_rules() -> None:
    config = AppConfig(
        metrics=MetricsConfig(gates=[GateRule(metric="backend_ready", op="==", value=1)])
    )

    assert config.metrics.gates[0].metric == "backend_ready"
