"""
Fixtures: bring up stubs, render a gateway config pointing at them, launch the
gateway under test, wait for health, tear down.

The gateway launch is parameterized so this suite adapts to the real entrypoint
WITHOUT editing tests:

  GATEWAY_CMD : shell command template to start the gateway. Receives {config}
                and {port}. Default assumes a module entrypoint; override to match.
                e.g.  GATEWAY_CMD="python -m opportunistic_llm_gateway --config {config}"
  GATEWAY_HEALTH_PATH : default /healthz

The config written here matches the agreed rule-driven YAML shape. If haka's keys
differ, only this template (CONFIG_TEMPLATE) changes — tests stay intact.
"""
import os
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest
import yaml

from stubs import BackendStub, MetricsStub


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def make_config(gw_port, backend, metrics, *, max_concurrency=2,
                max_output_tokens=512, on_exceed="reject", max_body_bytes=4096,
                allowed_models=None, poll_interval_s=0.2, staleness_timeout_s=1.0):
    return {
        "server": {"host": "127.0.0.1", "port": gw_port},
        "upstream": {"base_url": backend.base_url, "timeout_s": 30},
        "metrics": {
            "url": metrics.url,
            "poll_interval_s": poll_interval_s,
            "staleness_timeout_s": staleness_timeout_s,
            "multi_series": "max",
            "gates": [
                {"metric": "vllm:num_requests_waiting", "op": "==", "value": 0},
                {"metric": "vllm:num_requests_running", "op": "<=", "value": 8},
                {"metric": "vllm:kv_cache_usage_perc", "op": "<=", "value": 0.6},
            ],
        },
        "admission": {"max_concurrency": max_concurrency, "retry_after_s": 2},
        "limits": {
            "max_output_tokens": max_output_tokens,
            "on_exceed": on_exceed,
            "max_body_bytes": max_body_bytes,
            "allowed_models": allowed_models or [],
        },
    }


class GatewayHandle:
    def __init__(self, base_url, proc, backend, metrics, cfg):
        self.base_url = base_url
        self.proc = proc
        self.backend = backend
        self.metrics = metrics
        self.cfg = cfg

    def url(self, path):
        return self.base_url + path


@pytest.fixture
def gateway(tmp_path):
    """Factory: gateway(**config_overrides) -> GatewayHandle (gate open by default)."""
    procs, stubs = [], []

    def _make(**overrides):
        backend = BackendStub().start()
        stubs.append(backend)
        metrics = MetricsStub().start()
        stubs.append(metrics)
        metrics.set(**{  # gate OPEN by default
            "vllm:num_requests_waiting": 0.0,
            "vllm:num_requests_running": 0.0,
            "vllm:kv_cache_usage_perc": 0.0,
        })
        gw_port = _free_port()
        cfg = make_config(gw_port, backend, metrics, **overrides)
        cfg_path = tmp_path / f"gw_{gw_port}.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg))

        default_cmd = f"{sys.executable} -m opportunistic_llm_gateway --config {{config}}"
        cmd_tmpl = os.getenv(
            "GATEWAY_CMD",
            default_cmd,
        )
        cmd = cmd_tmpl.format(config=str(cfg_path), port=gw_port)
        proc = subprocess.Popen(cmd, shell=True, start_new_session=True)
        procs.append(proc)

        base = f"http://127.0.0.1:{gw_port}"
        health = os.getenv("GATEWAY_HEALTH_PATH", "/healthz")
        deadline = time.time() + 20
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"gateway exited early (rc={proc.returncode}); cmd={cmd}")
            try:
                if httpx.get(base + health, timeout=1).status_code < 500:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("gateway did not become healthy in time")
        return GatewayHandle(base, proc, backend, metrics, cfg)

    yield _make

    for p in procs:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        try:
            p.wait(timeout=5)
        except Exception:
            os.killpg(p.pid, signal.SIGKILL)
    for s in stubs:
        s.stop()
