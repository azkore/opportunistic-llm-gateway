from opportunistic_llm_gateway.config import AppConfig, GateRule, MetricsConfig
from opportunistic_llm_gateway.metrics import build_snapshot, evaluate_rule, parse_prometheus_text


def test_parse_prometheus_text_collects_multiple_series() -> None:
    samples = parse_prometheus_text(
        """
        # HELP backend_running running requests
        backend_running{model="a"} 3
        backend_running{model="b"} 7
        backend_waiting 0
        """
    )

    assert samples["backend_running"] == [3.0, 7.0]
    assert samples["backend_waiting"] == [0.0]


def test_build_snapshot_uses_configured_reducer() -> None:
    config = AppConfig(
        metrics=MetricsConfig(
            multi_series="max",
            gates=[GateRule(metric="backend_running", op="<=", value=8)],
        )
    )

    snapshot = build_snapshot(
        "backend_running{worker=\"a\"} 2\nbackend_running{worker=\"b\"} 9\n",
        config,
    )

    assert snapshot.values == {"backend_running": 9.0}


def test_evaluate_rule_supports_threshold_operators() -> None:
    assert evaluate_rule(GateRule(metric="m", op="<=", value=3), 3)
    assert not evaluate_rule(GateRule(metric="m", op="<", value=3), 3)
    assert evaluate_rule(GateRule(metric="m", op="==", value=3), 3)
