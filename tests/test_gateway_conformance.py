"""
Black-box conformance tests for the load-gated opportunistic LLM gateway.

Asserts the AGREED API contract — not the implementation:
  - health: /healthz, /readyz, /status
  - gate-open: request is proxied to the backend
  - gate-closed (prod busy): 429 + Retry-After, backend NOT hit
  - metrics stale/unavailable: 503 (fail-closed), backend NOT hit
  - local concurrency cap: at most max_concurrency reach backend; excess 429
  - body-size limit: oversized body rejected (413), backend NOT hit
  - output caps: over-limit rejected in reject mode (400) / clamped in clamp mode
  - default output-token injection: absent -> backend sees the configured default
  - streaming passthrough: SSE chunks arrive incrementally, [DONE] preserved

Status codes follow the contract (429 closed / 503 stale / 413 too-large / 400 reject).
If haka's impl chose different codes, adjust the constants below in one place.
"""
import json
import time
import concurrent.futures as cf

import httpx

CHAT = "/v1/chat/completions"
CODE_GATED = 429
CODE_FAILCLOSED = 503
CODE_TOO_LARGE = 413
CODE_REJECT = 400


def _chat_body(**kw):
    b = {"model": "MODEL", "messages": [{"role": "user", "content": "hi"}]}
    b.update(kw)
    return b


# ---- health ---------------------------------------------------------------

def test_healthz_ok(gateway):
    gw = gateway()
    r = httpx.get(gw.url("/healthz"), timeout=5)
    assert r.status_code == 200


def test_readyz_reflects_metrics(gateway):
    gw = gateway()
    assert httpx.get(gw.url("/readyz"), timeout=5).status_code == 200
    # Gate closed because the backend is busy is normal operation, not unready.
    gw.metrics.set(**{"vllm:num_requests_waiting": 1.0})
    time.sleep(0.5)
    assert httpx.get(gw.url("/readyz"), timeout=5).status_code == 200
    # make metrics unavailable and let snapshot age out -> not ready
    gw.metrics.available = False
    time.sleep(1.5)
    assert httpx.get(gw.url("/readyz"), timeout=5).status_code >= 500


def test_status_exposes_gate_and_snapshot(gateway):
    gw = gateway()
    r = httpx.get(gw.url("/status"), timeout=5)
    assert r.status_code == 200
    body = r.json()
    # contract: status surfaces a gate decision and the cached snapshot/age
    txt = json.dumps(body).lower()
    assert "gate" in txt
    assert any(k in txt for k in ("snapshot", "metric", "age", "waiting", "running"))


# ---- admission ------------------------------------------------------------

def test_gate_open_proxies(gateway):
    gw = gateway()
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=16), timeout=30)
    assert r.status_code == 200
    assert gw.backend.stats()["count"] == 1


def test_gate_closed_returns_429_and_does_not_forward(gateway):
    gw = gateway()
    gw.metrics.set(**{"vllm:num_requests_waiting": 1.0})  # prod queueing
    time.sleep(0.5)  # let the poller pick it up
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=16), timeout=30)
    assert r.status_code == CODE_GATED
    assert "retry-after" in {k.lower() for k in r.headers}
    assert gw.backend.stats()["count"] == 0


def test_gate_closed_on_running_threshold(gateway):
    gw = gateway()
    gw.metrics.set(**{"vllm:num_requests_running": 9.0})  # > threshold 8
    time.sleep(0.5)
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=16), timeout=30)
    assert r.status_code == CODE_GATED
    assert gw.backend.stats()["count"] == 0


def test_gate_closed_on_kv_threshold(gateway):
    gw = gateway()
    gw.metrics.set(**{"vllm:gpu_cache_usage_perc": 0.7})  # > 0.6
    time.sleep(0.5)
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=16), timeout=30)
    assert r.status_code == CODE_GATED
    assert gw.backend.stats()["count"] == 0


def test_metrics_unavailable_fails_closed_503(gateway):
    gw = gateway()
    gw.metrics.available = False
    time.sleep(1.5)  # exceed staleness_timeout_s
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=16), timeout=30)
    assert r.status_code == CODE_FAILCLOSED
    assert gw.backend.stats()["count"] == 0


def test_concurrency_cap_enforced(gateway):
    gw = gateway(max_concurrency=2)
    # backend holds each request ~0.5s, so 6 concurrent will overlap
    def fire():
        return httpx.post(gw.url(CHAT), json=_chat_body(stream=True, max_tokens=16),
                          timeout=30).status_code
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        codes = list(ex.map(lambda _: fire(), range(6)))
    stats = gw.backend.stats()
    assert stats["max_inflight"] <= 2, f"semaphore breached: {stats['max_inflight']}"
    assert codes.count(CODE_GATED) >= 1  # some excess shed as 429


# ---- limits ---------------------------------------------------------------

def test_body_size_limit_rejected(gateway):
    gw = gateway(max_body_bytes=2048)
    big = "x" * 8000
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=16,
                   messages=[{"role": "user", "content": big}]), timeout=30)
    assert r.status_code == CODE_TOO_LARGE
    assert gw.backend.stats()["count"] == 0


def test_max_tokens_over_limit_rejected(gateway):
    gw = gateway(max_output_tokens=64, on_exceed="reject")
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=10_000), timeout=30)
    assert r.status_code == CODE_REJECT
    assert gw.backend.stats()["count"] == 0


def test_max_tokens_over_limit_clamped(gateway):
    gw = gateway(max_output_tokens=64, on_exceed="clamp")
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_tokens=10_000), timeout=30)
    assert r.status_code == 200
    got = gw.backend.stats()["requests"][-1]["max_tokens"]
    assert got == 64, f"expected clamp to 64, backend saw {got}"


def test_max_completion_tokens_over_limit_rejected(gateway):
    gw = gateway(max_output_tokens=64, on_exceed="reject")
    r = httpx.post(gw.url(CHAT), json=_chat_body(max_completion_tokens=10_000), timeout=30)
    assert r.status_code == CODE_REJECT
    assert gw.backend.stats()["count"] == 0


def test_output_multipliers_over_limit_rejected(gateway):
    gw = gateway(on_exceed="reject")
    for field in ("n", "best_of"):
        r = httpx.post(gw.url(CHAT), json=_chat_body(**{field: 2}), timeout=30)
        assert r.status_code == CODE_REJECT
    assert gw.backend.stats()["count"] == 0


def test_output_multipliers_over_limit_clamped(gateway):
    gw = gateway(on_exceed="clamp")
    r = httpx.post(gw.url(CHAT), json=_chat_body(n=3, best_of=4), timeout=30)
    assert r.status_code == 200
    got = gw.backend.stats()["requests"][-1]
    assert got["n"] == 1
    assert got["best_of"] == 1


def test_default_output_tokens_injected_when_absent(gateway):
    gw = gateway(max_output_tokens=128)
    r = httpx.post(gw.url(CHAT), json=_chat_body(), timeout=30)  # no token limit
    assert r.status_code == 200
    got = gw.backend.stats()["requests"][-1].get("max_completion_tokens")
    assert got == 128, f"expected injected default 128, backend saw {got}"


# ---- streaming ------------------------------------------------------------

def test_streaming_passthrough_incremental(gateway):
    gw = gateway()
    chunks, done = [], False
    t0 = time.perf_counter()
    arrival = []
    with httpx.stream("POST", gw.url(CHAT), json=_chat_body(stream=True, max_tokens=16),
                      timeout=30) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if not line or not line.startswith("data:"):
                continue
            if line.strip() == "data: [DONE]":
                done = True
                break
            arrival.append(time.perf_counter() - t0)
            chunks.append(line)
    assert done, "[DONE] sentinel not forwarded"
    assert len(chunks) >= 2, "expected multiple streamed chunks"
    # incremental, not buffered: last chunk arrives meaningfully after the first
    assert arrival[-1] - arrival[0] > 0.05
