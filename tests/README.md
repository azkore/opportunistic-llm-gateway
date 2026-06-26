# Gateway conformance + acceptance tests

Black-box tests for the load-gated opportunistic LLM gateway. They assert the
**API contract**, not the implementation, so they survive internal refactors.

## Layout
- `stubs.py` — self-contained controllable stubs (stdlib only):
  - `MetricsStub` — mutable Prometheus `/metrics`; can go "unavailable" (500) to
    drive the gateway into fail-closed.
  - `BackendStub` — OpenAI-compatible streaming backend; records every request it
    receives and tracks max concurrent in-flight.
- `conftest.py` — `gateway(**overrides)` fixture: starts stubs, writes a
  rule-driven YAML config pointing at them, launches the gateway, waits for health.
- `test_gateway_conformance.py` — the contract tests.
- `prod_isolation_bench.py` — separate **acceptance** tool (not a unit test); see below.

## Wiring to the real gateway (no test edits needed)
The launch command is parameterized via env:
```bash
export GATEWAY_CMD="python -m opportunistic_llm_gateway --config {config}"   # {config}/{port} substituted
export GATEWAY_HEALTH_PATH="/healthz"                                        # default
pip install httpx pytest pyyaml
pytest -v
```
If your config keys differ from the agreed shape, change `CONFIG_TEMPLATE`/`make_config`
in `conftest.py` only — the tests stay as-is.

If you chose different status codes, adjust the constants at the top of
`test_gateway_conformance.py` (`CODE_GATED`/`CODE_FAILCLOSED`/`CODE_TOO_LARGE`/`CODE_REJECT`).

## What's covered
health (`/healthz` `/readyz` `/status`), gate-open proxy, gate-closed→429+Retry-After
(on each of waiting/running/kv), fail-closed→503 on stale/unavailable metrics,
concurrency-cap enforcement, body-size limit, output/multiplier reject + clamp
modes, default output-token injection, streaming passthrough integrity.

## Acceptance benchmark (run deliberately, never in CI-against-prod)
`prod_isolation_bench.py` measures whether low-pri traffic perturbs the **priority**
endpoint's p99. Single-variable A/B: same probe throughout; phase A baseline vs
phase B with low-pri through the gateway at its cap.
```bash
python prod_isolation_bench.py --priority-url ... --lowpri-url ... --model ... --dry-run
```
`--dry-run` prints the plan and sends nothing. Running against a real priority
endpoint generates load on it — get explicit authorization and keep `--probe-rate`
light first. Exits non-zero if p99 TTFT/ITL deltas exceed the budget.
```
