from __future__ import annotations

import argparse
import os
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from .config import AppConfig, get_config, load_config
from .limiter import LocalConcurrencyLimiter
from .metrics import GateDecision, MetricPoller
from .validation import validate_and_transform_body

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class AppState:
    def __init__(self, config: AppConfig):
        self.config = config
        self.client = httpx.AsyncClient(timeout=config.upstream.timeout_s)
        self.metrics_client = httpx.AsyncClient()
        self.poller = MetricPoller(config, self.metrics_client)
        self.limiter = LocalConcurrencyLimiter(config.admission.max_concurrency)
        self.counters: Counter[str] = Counter()

    async def close(self) -> None:
        await self.poller.stop()
        await self.client.aclose()
        await self.metrics_client.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    state = AppState(get_config())
    app.state.gateway = state
    await state.poller.poll_once()
    state.poller.start()
    try:
        yield
    finally:
        await state.close()


app = FastAPI(
    title="Opportunistic LLM Gateway",
    description="Metric-gated OpenAI-compatible proxy for low-priority LLM traffic.",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz(request: Request) -> Response:
    state = gateway_state(request)
    decision = state.poller.decision()
    if decision.status_code == 503:
        return JSONResponse(
            status_code=503,
            content={"ready": False, "reason": decision.reason},
        )
    return JSONResponse(content={"ready": True})


@app.get("/status")
async def status(request: Request) -> dict[str, Any]:
    state = gateway_state(request)
    decision = state.poller.decision()
    snapshot = decision.snapshot
    return {
        "gate_open": decision.open,
        "reason": decision.reason,
        "status_code": decision.status_code,
        "in_flight": state.limiter.in_flight,
        "local_concurrency_limit": state.limiter.limit,
        "last_metrics_error": state.poller.last_error,
        "rules": [
            {
                "name": result.rule.name,
                "metric": result.rule.metric,
                "op": result.rule.op,
                "expected": result.rule.value,
                "actual": result.value,
                "passed": result.passed,
                "reason": result.reason,
            }
            for result in decision.results
        ],
        "snapshot": None
        if snapshot is None
        else {
            "age_seconds": snapshot.age_seconds(),
            "values": snapshot.values,
        },
    }


@app.get("/metrics")
async def gateway_metrics(request: Request) -> PlainTextResponse:
    state = gateway_state(request)
    decision = state.poller.decision()
    lines = [
        "# HELP opportunistic_llm_gateway_requests_total Requests handled by result.",
        "# TYPE opportunistic_llm_gateway_requests_total counter",
    ]
    for result in ["admitted", "rejected"]:
        lines.append(
            f'opportunistic_llm_gateway_requests_total{{result="{result}"}} '
            f"{state.counters[result]}"
        )
    lines.extend(
        [
            "# HELP opportunistic_llm_gateway_in_flight Current admitted requests in flight.",
            "# TYPE opportunistic_llm_gateway_in_flight gauge",
            f"opportunistic_llm_gateway_in_flight {state.limiter.in_flight}",
            "# HELP opportunistic_llm_gateway_gate_open Whether the admission gate is open.",
            "# TYPE opportunistic_llm_gateway_gate_open gauge",
            f"opportunistic_llm_gateway_gate_open {1 if decision.open else 0}",
        ]
    )
    return PlainTextResponse("\n".join(lines) + "\n")


@app.get("/v1/models")
async def models(request: Request) -> Response:
    state = gateway_state(request)
    upstream_response = await state.client.get(
        make_upstream_url(state.config, request),
        headers=forward_headers(request, state.config),
    )
    return Response(
        content=upstream_response.content,
        status_code=upstream_response.status_code,
        headers=response_headers(upstream_response, strip_content_encoding=True),
        media_type=upstream_response.headers.get("content-type"),
    )


@app.post("/v1/{path:path}")
async def proxy_v1(path: str, request: Request) -> Response:
    state = gateway_state(request)
    route_path = f"/v1/{path}"
    if route_path not in state.config.limits.allowed_paths:
        raise HTTPException(status_code=404, detail="path is not enabled")

    body = validate_and_transform_body(
        await read_limited_body(request, state.config),
        route_path,
        state.config,
    )

    decision = state.poller.decision()
    if not decision.open:
        state.counters["rejected"] += 1
        return reject(state, decision)

    limit = await state.limiter.try_acquire()
    if not limit.acquired:
        state.counters["rejected"] += 1
        return reject_with_status(state, 429, "local_concurrency_limit")

    decision = state.poller.decision()
    if not decision.open:
        await state.limiter.release()
        state.counters["rejected"] += 1
        return reject(state, decision)

    try:
        upstream_request = state.client.build_request(
            "POST",
            make_upstream_url(state.config, request),
            content=body,
            headers=forward_headers(request, state.config),
        )
        upstream_response = await state.client.send(upstream_request, stream=True)
    except Exception:
        await state.limiter.release()
        raise

    state.counters["admitted"] += 1

    async def stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream_response.aiter_raw():
                yield chunk
        finally:
            await upstream_response.aclose()
            await state.limiter.release()

    return StreamingResponse(
        stream(),
        status_code=upstream_response.status_code,
        headers=response_headers(upstream_response),
        media_type=upstream_response.headers.get("content-type"),
    )


def gateway_state(request: Request) -> AppState:
    return request.app.state.gateway


async def read_limited_body(request: Request, config: AppConfig) -> bytes:
    limit = config.limits.max_body_bytes
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > limit:
                raise HTTPException(status_code=413, detail="request body too large")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid content-length header") from exc

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="request body too large")
    return bytes(body)


def reject(state: AppState, decision: GateDecision) -> JSONResponse:
    return reject_with_status(state, decision.status_code, decision.reason)


def reject_with_status(state: AppState, status_code: int, reason: str) -> JSONResponse:
    headers = {}
    if status_code == 429:
        headers["Retry-After"] = str(state.config.admission.retry_after_s)
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content={"error": "low-priority admission gate closed", "reason": reason},
    )


def make_upstream_url(config: AppConfig, request: Request) -> str:
    base = config.upstream.base_url.rstrip("/")
    query = request.url.query
    return f"{base}{request.url.path}" + (f"?{query}" if query else "")


def forward_headers(request: Request, config: AppConfig) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        lower = key.lower()
        if lower in HOP_BY_HOP_HEADERS or lower == "host" or lower == "content-length":
            continue
        headers[key] = value
    if config.upstream.api_key:
        headers["Authorization"] = f"Bearer {config.upstream.api_key}"
    return headers


def response_headers(response: httpx.Response, *, strip_content_encoding: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in response.headers.items():
        lower = key.lower()
        if lower in HOP_BY_HOP_HEADERS or lower == "content-length":
            continue
        if strip_content_encoding and lower == "content-encoding":
            continue
        headers[key] = value
    return headers


def run() -> None:
    parser = argparse.ArgumentParser(description="Run the opportunistic LLM gateway")
    parser.add_argument(
        "--config",
        help="Path to a YAML config file. Equivalent to GATEWAY_CONFIG.",
    )
    args = parser.parse_args()
    if args.config:
        os.environ["GATEWAY_CONFIG"] = args.config
        get_config.cache_clear()
    config = load_config()
    uvicorn.run(
        "opportunistic_llm_gateway.main:app",
        host=config.server.host,
        port=config.server.port,
    )


if __name__ == "__main__":
    run()
