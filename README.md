# opportunistic-llm-gateway

A small Dockerized OpenAI-compatible proxy for low-priority LLM traffic.

It polls a backend Prometheus `/metrics` endpoint, evaluates configured gate
rules, and either forwards a request to the backend or rejects it before it can
consume inference capacity.

## What problem it solves

Many inference clusters have idle troughs, but sending best-effort work directly
to the same backend as priority traffic can hurt latency when priority traffic
returns.

This gateway gives low-priority callers an explicit, reversible path:

- admit work only when backend metrics say there is headroom
- fail closed when backend state is unknown
- cap local low-priority concurrency to avoid request bursts
- cap request size and output length before forwarding
- leave priority traffic and the backend server unchanged

It is meant for opportunistic/background/test workloads. It does not make shared
hardware isolated; admitted low-priority requests still share the backend while
they run.

## How it works

1. A background poller scrapes a configured Prometheus text endpoint.
2. The gateway reduces metric series with a configured reducer (`max`, `min`,
   `sum`, or `first`).
3. Each request is admitted only if every configured gate rule passes and the
   local concurrency limit has room.
4. If the gate is closed, the gateway returns `429` with `Retry-After`.
5. If metrics are unavailable or stale, it returns `503`.
6. If admitted, it proxies the request to the OpenAI-compatible backend and
   streams the response back without buffering the full completion.

## Status

This is a minimal v1. It is intentionally not a full API gateway.

It does **not** provide built-in TLS, authentication, per-user quotas, billing,
or durable queues. Put it behind an edge proxy or private network if clients are
not trusted.

## Endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /healthz` | Liveness check. |
| `GET /readyz` | Ready unless backend metrics are missing or stale. A closed gate still reports ready. |
| `GET /status` | Current gate decision, rule results, metric age, and in-flight count. |
| `GET /metrics` | Prometheus metrics for the gateway itself. |
| `GET /v1/models` | Passthrough to the backend; not gated. |
| `POST /v1/chat/completions` | Gated OpenAI-compatible chat completions proxy. |
| `POST /v1/completions` | Gated OpenAI-compatible completions proxy. |

Enabled proxy paths are configurable. Enabling a path proxies it to the
backend unchanged, subject to the gateway's admission and request limits.

## Quick start with Docker

Create `config.yaml`:

```yaml
server:
  host: 0.0.0.0
  port: 8080

upstream:
  base_url: http://llm-backend:8000
  timeout_s: 600
  # api_key: optional-upstream-bearer-token

metrics:
  url: http://llm-backend:8000/metrics
  poll_interval_s: 1
  timeout_s: 2
  staleness_timeout_s: 5
  multi_series: max
  gates:
    # Example vLLM metric names. Replace these for other backends.
    - name: no backend queue
      metric: "vllm:num_requests_waiting"
      op: "=="
      value: 0
    - name: running requests below low-priority threshold
      metric: "vllm:num_requests_running"
      op: "<="
      value: 8
    - name: KV cache usage below low-priority threshold
      metric: "vllm:kv_cache_usage_perc"
      op: "<="
      value: 0.6

admission:
  max_concurrency: 2
  retry_after_s: 2

limits:
  max_output_tokens: 512
  max_choices: 1
  max_best_of: 1
  on_exceed: reject   # reject or clamp
  max_body_bytes: 1048576
  allowed_models: []  # empty means any model
  allowed_paths:
    - /v1/chat/completions
    - /v1/completions
```

Run:

```bash
docker run --rm \
  -p 8080:8080 \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -e GATEWAY_CONFIG=/app/config.yaml \
  opportunistic-llm-gateway:latest
```

Check status:

```bash
curl -s http://localhost:8080/status
```

Send a low-priority request:

```bash
curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "example-model",
    "messages": [{"role": "user", "content": "Say hello"}],
    "max_tokens": 64
  }'
```

If the backend is busy, the response is retryable:

```text
HTTP/1.1 429 Too Many Requests
Retry-After: 2
```

If metrics are missing or stale, the response is:

```text
HTTP/1.1 503 Service Unavailable
```

Interpretation:

- `429` means the backend is healthy but has no configured low-priority
  headroom right now. Retry after the `Retry-After` delay.
- `503` means the gateway cannot see backend state and is failing closed.
  Retrying immediately will not help until metrics recover.

## Docker Compose example

```yaml
services:
  gateway:
    image: opportunistic-llm-gateway:latest
    ports:
      - "8080:8080"
    environment:
      GATEWAY_CONFIG: /app/config.yaml
    volumes:
      - ./config.yaml:/app/config.yaml:ro
    restart: unless-stopped
```

## Configuration reference

Set `GATEWAY_CONFIG=/path/to/config.yaml`, or start the module with
`python -m opportunistic_llm_gateway --config /path/to/config.yaml`, to choose
the YAML config file.

### `server`

| Field | Default | Meaning |
| --- | --- | --- |
| `host` | `0.0.0.0` | Address to bind. |
| `port` | `8080` | Port to listen on when started via `python -m opportunistic_llm_gateway`. |

The Docker image uses this module entrypoint, so these settings apply in the
container too.

### `upstream`

| Field | Default | Meaning |
| --- | --- | --- |
| `base_url` | `http://127.0.0.1:8000` | OpenAI-compatible backend base URL. |
| `timeout_s` | `600` | Timeout for proxied requests. `null` disables httpx's total timeout and can leave low-priority slots stuck behind a stalled backend. |
| `api_key` | `null` | Optional bearer token to send upstream. |

`UPSTREAM_BASE_URL` and `UPSTREAM_API_KEY` environment variables override the
file values.

### `metrics`

| Field | Default | Meaning |
| --- | --- | --- |
| `url` | `http://127.0.0.1:8000/metrics` | Prometheus text endpoint to poll. |
| `poll_interval_s` | `1` | Poll interval. |
| `timeout_s` | `2` | Metrics request timeout. |
| `staleness_timeout_s` | `5` | Maximum accepted snapshot age. Older snapshots fail closed. |
| `multi_series` | `max` | Reducer for metrics with multiple series: `max`, `min`, `sum`, `first`. |
| `gates` | `[]` | Gate rules. All rules must pass. |

`METRICS_URL` overrides the file value.

### Gate rules

Each rule compares one reduced metric value with a threshold:

```yaml
- name: human-readable reason
  metric: backend_metric_name
  op: "<="
  value: 8
```

Supported operators: `==`, `!=`, `<`, `<=`, `>`, `>=`.

Rules are generic. vLLM metric names in examples are only examples.

### `admission`

| Field | Default | Meaning |
| --- | --- | --- |
| `max_concurrency` | `2` | Local in-flight request cap for admitted low-priority traffic. |
| `retry_after_s` | `2` | `Retry-After` value on `429` responses. |

The local cap protects the backend from bursts that arrive between metrics
polls.
It is process-local: running multiple gateway processes or replicas multiplies
the effective cap unless you add shared accounting outside this service.

### `limits`

| Field | Default | Meaning |
| --- | --- | --- |
| `max_output_tokens` | `512` | Maximum `max_tokens` / `max_completion_tokens`; also injected when omitted on completion routes. Set `null` to disable. |
| `max_choices` | `1` | Maximum `n` value. Set `null` to disable. |
| `max_best_of` | `1` | Maximum legacy completions `best_of` value. Set `null` to disable. |
| `on_exceed` | `reject` | `reject` over-limit requests or `clamp` them to the limit. |
| `max_body_bytes` | `1048576` | Maximum JSON request body size. |
| `allowed_models` | `[]` | Optional model allowlist. Empty means any model. |
| `allowed_paths` | chat + completions | Proxy paths enabled by this gateway. |

The gateway uses byte limits instead of token limits so it stays backend- and
model-agnostic. If you need tokenizer-aware limits, add that as a deployment
specific layer.

Default output-token injection is implemented only for the built-in completion
routes (`/v1/chat/completions` and `/v1/completions`). If you enable another
generative route in `allowed_paths`, field caps still apply where the field
names match, but omitted output limits are not injected automatically.

## Development

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest
ruff check .
docker build -t opportunistic-llm-gateway:latest .
```

## Limitations

- Accepted requests run to completion. v1 does not abort or resume in-flight
  low-priority requests when the gate closes later.
- The gate is only as good as the metrics you configure.
- The gateway does not infer backend capacity from GPU utilization; use backend
  scheduler/cache gauges where possible.
- It does not authenticate callers. Use a trusted network, reverse proxy, VPN, or
  API gateway if exposed outside a controlled test environment.
- It does not hide the fact that low-priority and priority traffic share the same
  backend while low-priority requests are running.
