#!/usr/bin/env python3
"""Load test of the Composite: stepped concurrency, real signed partner queries.

Each request is what a partner sends: a consent signed by the partner for one farmer,
inside a query signed by the partner, posted to the Composite's use-case query endpoint.
So every request goes the whole way: the Composite, the Exchange Consent Manager, each
registry's Partner API (and, behind it, the department's Partner Management and Consent
Manager), and the Composite's signed answer.

The partner and its policy must already be in place: run scripts/test_install.py first.
Run this close to the Composite (e.g. as a pod in the Exchange's namespace, against the
Composite's Service) so the client and the network in between are not what is measured.

  python scripts/load_test_composite.py \\
      --url http://composite-api.agrix.svc --use-case loan-profile \\
      --partner bank-a --kid <kid> --key bank-a.key.pem --subjects subjects.txt \\
      --steps 1,5,10,25,50 --step-seconds 180 --out results.json

The use case's per-partner rate limit (limits.rate_per_partner) must be raised for the
test, or the limiter is what is measured.

Output: one JSON line per finished step on stdout, and all results in --out.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import httpx
from cryptography.hazmat.primitives import serialization

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_install import (  # noqa: E402  (the same signing as the install test)
    build_query,
    jwk_public_pem,
    jws_header,
    load_public,
    make_consent,
    verify_response,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pct(sorted_values, p):
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(sorted_values) - 1)
    return round(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo), 1)


class Target:
    def __init__(self, a):
        self.a = a
        with open(a.key, "rb") as f:
            self.key = serialization.load_pem_private_key(f.read(), password=None)
        with open(a.subjects) as f:
            self.subjects = [s.strip() for s in f if s.strip()]
        if not self.subjects:
            raise SystemExit("no subjects in " + a.subjects)
        self.url = f"{a.url.rstrip('/')}/composite/v1/use-cases/{a.use_case}/query"

    async def prepare(self, http: httpx.AsyncClient):
        r = await http.get(f"{self.a.url.rstrip('/')}/composite/v1/use-cases/{self.a.use_case}")
        r.raise_for_status()
        d = r.json()
        self.purpose = d.get("purpose") or ""
        declared = d.get("consent_scopes") or {}
        self.scopes = {c: sorted(set(s.get("required", []) + s.get("optional", []))) for c, s in declared.items()}
        r = await http.get(f"{self.a.url.rstrip('/')}/.well-known/jwks.json")
        r.raise_for_status()
        self.keys = {k.get("kid"): load_public(jwk_public_pem(k)) for k in r.json().get("keys") or []}

    def request(self) -> dict:
        subject = {"type": self.a.subject_type, "value": random.choice(self.subjects)}
        consent = make_consent(self.key, partner=self.a.partner, kid=self.a.kid, subject=subject,
                               purpose=self.purpose, scopes=self.scopes)
        return build_query(self.key, partner=self.a.partner, kid=self.a.kid, composite=self.a.composite_id,
                           subject=subject, consent_jws=consent)


async def one(http, t: Target, verify: bool):
    """(latency ms, outcome, per-source statuses)."""
    env = t.request()
    started = time.perf_counter()
    try:
        r = await http.post(t.url, json=env)
    except httpx.TimeoutException:
        return (time.perf_counter() - started) * 1000, "client_timeout", {}
    except httpx.HTTPError as e:
        return (time.perf_counter() - started) * 1000, f"client_error:{type(e).__name__}", {}
    ms = (time.perf_counter() - started) * 1000
    try:
        body = r.json()
    except ValueError:
        return ms, f"http_{r.status_code}_not_json", {}
    header, msg = (body.get("header") or {}), (body.get("message") or {})
    sources = {sid: (s or {}).get("status") for sid, s in (msg.get("sources") or {}).items()}
    if r.status_code != 200 or header.get("status") != "succ":
        code = (msg.get("error") or {}).get("code") or header.get("status_reason_code") or "-"
        return ms, f"http_{r.status_code}:{code}", sources
    if any(v not in ("ok", "no_record") for v in sources.values()):
        return ms, "source_failed", sources
    if verify:
        key = t.keys.get(jws_header(body.get("signature") or "").get("kid"))
        if not key or verify_response(body, key) != "valid":
            return ms, "bad_signature", sources
    return ms, "ok", sources


async def run_step(t: Target, concurrency: int, seconds: float, warmup: float, verify_every: int):
    limits = httpx.Limits(max_connections=concurrency + 5, max_keepalive_connections=concurrency + 5)
    async with httpx.AsyncClient(timeout=t.a.timeout, limits=limits) as http:
        results, sent = [], [0]
        start = time.monotonic()
        measure_from, end = start + warmup, start + warmup + seconds

        async def worker():
            while time.monotonic() < end:
                sent[0] += 1
                verify = verify_every > 0 and sent[0] % verify_every == 0
                t0 = time.monotonic()
                ms, outcome, sources = await one(http, t, verify)
                if t0 >= measure_from:
                    results.append((ms, outcome, sources))

        started_at = now_iso()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.monotonic() - measure_from
    lat_ok = sorted(ms for ms, o, _ in results if o == "ok")
    lat_all = sorted(ms for ms, _, _ in results)
    outcomes = Counter(o for _, o, _ in results)
    src = Counter(f"{sid}:{st}" for _, _, s in results for sid, st in s.items())
    n, ok = len(results), outcomes.get("ok", 0)
    return {
        "concurrency": concurrency, "started_at": started_at, "ended_at": now_iso(),
        "measured_seconds": round(elapsed, 1), "requests": n, "ok": ok,
        "error_rate_pct": round(100 * (n - ok) / n, 2) if n else None,
        "throughput_rps": round(n / elapsed, 2) if elapsed else None,
        "ok_rps": round(ok / elapsed, 2) if elapsed else None,
        "latency_ok_ms": {"p50": pct(lat_ok, 50), "p90": pct(lat_ok, 90), "p95": pct(lat_ok, 95),
                          "p99": pct(lat_ok, 99), "max": round(lat_ok[-1], 1) if lat_ok else None,
                          "mean": round(statistics.fmean(lat_ok), 1) if lat_ok else None},
        "latency_all_p95_ms": pct(lat_all, 95),
        "outcomes": dict(outcomes), "sources": dict(src),
    }


async def main_async(a):
    t = Target(a)
    async with httpx.AsyncClient(timeout=30) as http:
        await t.prepare(http)
    print(json.dumps({"event": "start", "at": now_iso(), "url": t.url, "purpose": t.purpose,
                      "registries": sorted(t.scopes), "subjects": len(t.subjects),
                      "steps": a.steps, "step_seconds": a.step_seconds}), flush=True)
    steps = []
    for c in [int(x) for x in a.steps.split(",")]:
        s = await run_step(t, c, a.step_seconds, a.warmup, a.verify_every)
        steps.append(s)
        print(json.dumps({"event": "step", **s}), flush=True)
        if s["error_rate_pct"] is not None and s["error_rate_pct"] > a.stop_error_pct:
            print(json.dumps({"event": "stopped", "reason": f"error rate {s['error_rate_pct']}% > {a.stop_error_pct}%"}),
                  flush=True)
            break
        if a.pause:
            await asyncio.sleep(a.pause)
    out = {"url": t.url, "use_case": a.use_case, "partner": a.partner, "subjects": len(t.subjects),
           "registries": sorted(t.scopes), "steps": steps, "finished_at": now_iso()}
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=2)
    print(json.dumps({"event": "done", "at": now_iso()}), flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", required=True, help="the Composite's base URL, e.g. http://composite-api.agrix.svc")
    p.add_argument("--use-case", default="loan-profile")
    p.add_argument("--partner", default="bank-a")
    p.add_argument("--composite-id", default="agri-composite")
    p.add_argument("--kid", required=True, help="the partner key's kid in Partner Management")
    p.add_argument("--key", required=True, help="the partner's private key (PEM)")
    p.add_argument("--subjects", required=True, help="file with one subject ID per line")
    p.add_argument("--subject-type", default="FAYDA_FAN")
    p.add_argument("--steps", default="1,5,10,25,50", help="concurrent callers per step")
    p.add_argument("--step-seconds", type=float, default=180)
    p.add_argument("--warmup", type=float, default=15, help="seconds at each step's load before measuring")
    p.add_argument("--pause", type=float, default=10, help="seconds between steps")
    p.add_argument("--timeout", type=float, default=60, help="client timeout per request (s)")
    p.add_argument("--verify-every", type=int, default=20, help="check the response signature on every Nth request")
    p.add_argument("--stop-error-pct", type=float, default=50, help="stop after a step with more errors than this")
    p.add_argument("--out", default="")
    asyncio.run(main_async(p.parse_args(argv)))


if __name__ == "__main__":
    main()
