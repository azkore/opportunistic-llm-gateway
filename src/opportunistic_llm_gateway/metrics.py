from __future__ import annotations

import asyncio
import math
import operator
import re
import time
from dataclasses import dataclass
from typing import Iterable

import httpx

from .config import AppConfig, GateRule, Reducer

_SAMPLE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+(?P<value>[-+0-9.eE]+)"
)
_OPERATORS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


@dataclass(frozen=True)
class MetricSnapshot:
    values: dict[str, float]
    updated_at: float

    def age_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.updated_at)


@dataclass(frozen=True)
class RuleResult:
    rule: GateRule
    value: float | None
    passed: bool
    reason: str | None = None


@dataclass(frozen=True)
class GateDecision:
    open: bool
    reason: str
    status_code: int
    snapshot: MetricSnapshot | None
    results: list[RuleResult]


class MetricPoller:
    def __init__(self, config: AppConfig, client: httpx.AsyncClient):
        self._config = config
        self._client = client
        self._snapshot: MetricSnapshot | None = None
        self._last_error: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @property
    def snapshot(self) -> MetricSnapshot | None:
        return self._snapshot

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="metric-poller")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def poll_once(self) -> None:
        try:
            response = await self._client.get(
                self._config.metrics.url,
                timeout=self._config.metrics.timeout_s,
            )
            response.raise_for_status()
            snapshot = build_snapshot(response.text, self._config)
        except Exception as exc:  # noqa: BLE001 - stored for diagnostics; admission fails closed.
            async with self._lock:
                self._last_error = f"{type(exc).__name__}: {exc}"
            return

        async with self._lock:
            self._snapshot = snapshot
            self._last_error = None

    def decision(self) -> GateDecision:
        if not self._config.metrics.gates:
            return GateDecision(False, "no_gates_configured", 503, self._snapshot, [])

        snapshot = self._snapshot
        if snapshot is None:
            return GateDecision(False, "metrics_unavailable", 503, None, [])
        if snapshot.age_seconds() > self._config.metrics.staleness_timeout_s:
            return GateDecision(False, "metrics_stale", 503, snapshot, [])

        results: list[RuleResult] = []
        for rule in self._config.metrics.gates:
            value = snapshot.values.get(rule.metric)
            if value is None:
                result = RuleResult(rule=rule, value=None, passed=False, reason="missing_metric")
                results.append(result)
                return GateDecision(False, "missing_metric", 503, snapshot, results)
            else:
                result = RuleResult(rule=rule, value=value, passed=evaluate_rule(rule, value))
            results.append(result)
            if not result.passed:
                return GateDecision(
                    False,
                    result.reason or rule.name or f"gate_failed:{rule.metric}",
                    429,
                    snapshot,
                    results,
                )

        return GateDecision(True, "open", 200, snapshot, results)

    async def _run(self) -> None:
        while True:
            await self.poll_once()
            await asyncio.sleep(self._config.metrics.poll_interval_s)


def build_snapshot(text: str, config: AppConfig) -> MetricSnapshot:
    samples = parse_prometheus_text(text)
    values: dict[str, float] = {}
    for rule in config.metrics.gates:
        metric_samples = samples.get(rule.metric)
        if metric_samples is not None:
            values[rule.metric] = reduce_samples(metric_samples, config.metrics.multi_series)
    return MetricSnapshot(values=values, updated_at=time.monotonic())


def parse_prometheus_text(text: str) -> dict[str, list[float]]:
    samples: dict[str, list[float]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE_RE.match(line)
        if match is None:
            continue
        try:
            value = float(match.group("value"))
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        samples.setdefault(match.group("name"), []).append(value)
    return samples


def reduce_samples(values: Iterable[float], reducer: Reducer) -> float:
    vals = list(values)
    if not vals:
        raise ValueError("metric has no finite samples")
    if reducer == "max":
        return max(vals)
    if reducer == "min":
        return min(vals)
    if reducer == "sum":
        return sum(vals)
    if reducer == "first":
        return vals[0]
    raise ValueError(f"unsupported reducer: {reducer}")


def evaluate_rule(rule: GateRule, value: float) -> bool:
    return bool(_OPERATORS[rule.op](value, rule.value))
