#!/usr/bin/env python3
"""
prod_isolation_bench.py — acceptance benchmark for the load-gated low-priority gateway.

Question it answers: when low-priority traffic runs through the gateway at its
concurrency cap, does the PRIORITY endpoint's latency stay within noise?

Method (single-variable A/B, hold the probe constant):
  Phase A (baseline): probe the priority endpoint alone, record TTFT/ITL p50/p99.
  Phase B (treatment): start low-pri load through the gateway at its cap, keep the
                       SAME probe against the priority endpoint, record again.
  Pass = p99 TTFT and p99 ITL deltas (B vs A) within the configured budget.

SAFETY:
  - The priority endpoint may be real production. Running this generates load on it.
    Do NOT run against prod without explicit authorization and a representative,
    light probe profile. --dry-run prints the plan and exits.
  - The probe is intentionally low-rate; it measures, it does not stress.
  - Treats responses as opaque token streams — never logs prompt/response bodies.

Generic: no host/model baked in. Everything via CLI/env.
"""
import argparse
import asyncio
import json
import os
import sys
import time

try:
    import httpx
except ImportError:
    sys.exit("requires httpx:  pip install httpx")


def pct(xs, p):
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, int(round((p / 100.0) * (len(xs) - 1)))))
    return xs[k]


async def stream_once(client, url, model, prompt, max_tokens):
    """One streaming chat completion. Returns (ttft_s, itl_list_s) or None on error."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
    }
    t0 = time.perf_counter()
    ttft = None
    last = None
    itls = []
    try:
        async with client.stream("POST", url, json=body, timeout=120) as r:
            if r.status_code != 200:
                return None  # gated/err — excluded from priority-latency stats by caller
            async for line in r.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                if line.strip() == "data: [DONE]":
                    break
                now = time.perf_counter()
                if ttft is None:
                    ttft = now - t0
                else:
                    itls.append(now - last)
                last = now
    except Exception:
        return None
    if ttft is None:
        return None
    return ttft, itls


async def probe_loop(client, url, model, prompt, max_tokens, rate_hz, stop_evt, ttfts, itls):
    """Constant-rate probe of the PRIORITY endpoint; collects TTFT/ITL samples."""
    interval = 1.0 / rate_hz if rate_hz > 0 else 0.5
    while not stop_evt.is_set():
        res = await stream_once(client, url, model, prompt, max_tokens)
        if res:
            ttft, il = res
            ttfts.append(ttft)
            itls.extend(il)
        await asyncio.sleep(interval)


async def lowpri_loop(client, url, model, prompt, max_tokens, concurrency, stop_evt, counters):
    """Drive low-pri load through the GATEWAY at `concurrency` in flight."""
    async def one():
        while not stop_evt.is_set():
            res = await stream_once(client, url, model, prompt, max_tokens)
            counters["sent"] += 1
            if res is None:
                counters["rejected_or_err"] += 1
    await asyncio.gather(*[one() for _ in range(concurrency)])


async def measure_window(client, prio_url, args, seconds, with_lowpri):
    ttfts, itls = [], []
    counters = {"sent": 0, "rejected_or_err": 0}
    stop = asyncio.Event()
    tasks = [asyncio.create_task(
        probe_loop(client, prio_url, args.model, args.probe_prompt,
                   args.probe_max_tokens, args.probe_rate, stop, ttfts, itls))]
    if with_lowpri:
        tasks.append(asyncio.create_task(
            lowpri_loop(client, args.lowpri_url, args.model, args.lowpri_prompt,
                        args.lowpri_max_tokens, args.lowpri_concurrency, stop, counters)))
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    return ttfts, itls, counters


def summarize(tag, ttfts, itls):
    return {
        "phase": tag,
        "samples": len(ttfts),
        "ttft_p50_ms": round(pct(ttfts, 50) * 1000, 1),
        "ttft_p99_ms": round(pct(ttfts, 99) * 1000, 1),
        "itl_p50_ms": round(pct(itls, 50) * 1000, 1),
        "itl_p99_ms": round(pct(itls, 99) * 1000, 1),
    }


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--priority-url", default=os.getenv("PRIORITY_URL"),
                    help="OpenAI-compatible priority endpoint (e.g. http://host:8000/v1/chat/completions)")
    ap.add_argument("--lowpri-url", default=os.getenv("LOWPRI_URL"),
                    help="gateway endpoint for low-pri traffic")
    ap.add_argument("--model", default=os.getenv("BENCH_MODEL", "MODEL"))
    ap.add_argument("--probe-prompt", default="Summarize the concept of latency in one sentence.")
    ap.add_argument("--probe-max-tokens", type=int, default=64)
    ap.add_argument("--probe-rate", type=float, default=1.0, help="probe requests/sec (keep light)")
    ap.add_argument("--lowpri-prompt", default="Write a short paragraph about clouds.")
    ap.add_argument("--lowpri-max-tokens", type=int, default=256)
    ap.add_argument("--lowpri-concurrency", type=int, default=2, help="match the gateway semaphore cap")
    ap.add_argument("--seconds", type=int, default=120, help="duration per phase")
    ap.add_argument("--ttft-budget-pct", type=float, default=10.0)
    ap.add_argument("--itl-budget-pct", type=float, default=10.0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not args.priority_url or not args.lowpri_url:
        sys.exit("set --priority-url and --lowpri-url (or PRIORITY_URL/LOWPRI_URL)")

    plan = {
        "priority_url": args.priority_url, "lowpri_url": args.lowpri_url,
        "phases": ["A: baseline (probe only)", "B: treatment (probe + low-pri at cap)"],
        "seconds_per_phase": args.seconds, "probe_rate_hz": args.probe_rate,
        "lowpri_concurrency": args.lowpri_concurrency,
        "pass_if": f"p99 TTFT delta <= {args.ttft_budget_pct}% AND p99 ITL delta <= {args.itl_budget_pct}%",
    }
    if args.dry_run:
        print(json.dumps({"DRY_RUN": True, "plan": plan}, indent=2))
        print("\nNo requests sent. Confirm authorization before running against a production endpoint.")
        return

    async with httpx.AsyncClient() as client:
        print(json.dumps({"plan": plan}, indent=2), flush=True)
        print("\n[phase A] baseline — probing priority endpoint alone...", flush=True)
        a_t, a_i, _ = await measure_window(client, args.priority_url, args, args.seconds, with_lowpri=False)
        sa = summarize("A_baseline", a_t, a_i)
        print(json.dumps(sa, indent=2), flush=True)

        print("\n[phase B] treatment — low-pri running through gateway at cap...", flush=True)
        b_t, b_i, counters = await measure_window(client, args.priority_url, args, args.seconds, with_lowpri=True)
        sb = summarize("B_treatment", b_t, b_i)
        print(json.dumps({**sb, "lowpri": counters}, indent=2), flush=True)

    def delta_pct(a, b):
        return float("nan") if not a else round((b - a) / a * 100, 1)

    ttft_d = delta_pct(sa["ttft_p99_ms"], sb["ttft_p99_ms"])
    itl_d = delta_pct(sa["itl_p50_ms"] and sa["itl_p99_ms"], sb["itl_p99_ms"])
    verdict = (ttft_d <= args.ttft_budget_pct) and (itl_d <= args.itl_budget_pct)
    print("\n" + json.dumps({
        "ttft_p99_delta_pct": ttft_d, "itl_p99_delta_pct": itl_d,
        "ttft_budget_pct": args.ttft_budget_pct, "itl_budget_pct": args.itl_budget_pct,
        "VERDICT": "PASS — prod within budget" if verdict else "FAIL — prod degraded beyond budget",
    }, indent=2))
    sys.exit(0 if verdict else 1)


if __name__ == "__main__":
    asyncio.run(main())
