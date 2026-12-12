"""Gemini-outage drill (doc/runbooks/gemini-outage.md, Phase 8 task 8.6), against a local stack
started with a timed stub outage:

    DOCINTEL_GEMINI_STUB=true DOCINTEL_GEMINI_STUB_OUTAGE_S=90 \
      docker compose up -d --force-recreate api worker
    docker compose run --rm --no-deps -e BASE_URL=http://api:8000 test \
      python scripts/outage_drill.py

Checks the runbook's claims about what the system does on its own:
  1. sync requests fail with 503 UPSTREAM_UNAVAILABLE (+ Retry-After), and fail *fast* once the
     breakers are open;
  2. /health/ready reports the gemini check down;
  3. async jobs submitted during the outage are not lost or failed: they complete after recovery,
     without any restart.
"""

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from live_smoke import render_invoice  # same synthetic invoice as the other live checks

HEADERS = {"X-Client-Id": "outage-drill"}


def submit(client: httpx.Client, mode: str) -> httpx.Response:
    return client.post(
        "/api/v1/extract",
        params={"mode": mode},
        files={"file": ("invoice.png", render_invoice(), "image/png")},
        data={"schema_id": "invoice.v1"},
        headers=HEADERS,
    )


def main(args: argparse.Namespace) -> int:
    failures: list[str] = []

    def expect(ok: bool, what: str) -> None:
        print(f"  [{'ok' if ok else 'FAIL'}] {what}")
        if not ok:
            failures.append(what)

    with httpx.Client(base_url=args.base_url, timeout=60) as client:
        t0 = time.monotonic()
        print("1. sync during the outage")
        sync: list[tuple[int, float, str | None, Any]] = []
        for _ in range(args.sync_requests):
            start = time.monotonic()
            r = submit(client, "sync")
            code = r.json().get("code") if r.status_code >= 400 else None
            sync.append(
                (r.status_code, time.monotonic() - start, code, r.headers.get("retry-after"))
            )
        for status, took, code, retry_after in sync:
            print(f"     {status} {code} in {took:.2f}s (Retry-After: {retry_after})")
        expect(all(s == 503 for s, *_ in sync), "every sync request -> 503")
        expect(all(c == "UPSTREAM_UNAVAILABLE" for _, _, c, _ in sync), "code UPSTREAM_UNAVAILABLE")
        expect(all(ra is not None for *_, ra in sync), "Retry-After present")
        expect(sync[-1][1] < 1.0, f"fails fast once breakers are open ({sync[-1][1]:.2f}s < 1s)")

        print("2. readiness")
        ready = client.get("/health/ready")
        gemini = ready.json().get("checks", {}).get("gemini", {})
        print(f"     /health/ready {ready.status_code} gemini={gemini}")
        expect(gemini.get("status") != "ok", "gemini check reported down")

        print("3. async jobs submitted during the outage")
        jobs = []
        for _ in range(args.async_jobs):
            r = submit(client, "async")
            expect(r.status_code == 202, "async accepted (202) during the outage")
            jobs.append(r.json())
        print(f"     submitted {len(jobs)} jobs at t+{time.monotonic() - t0:.0f}s; waiting...")

        pending = {j["job_id"]: j for j in jobs}
        final: dict[str, str] = {}
        deadline = time.monotonic() + args.timeout
        while pending and time.monotonic() < deadline:
            for job_id, job in list(pending.items()):
                status = client.get(job["status_url"], headers=HEADERS).json()["status"]
                if status in ("COMPLETED", "FAILED"):
                    final[job_id] = status
                    del pending[job_id]
                    print(f"     {job_id} {status} at t+{time.monotonic() - t0:.0f}s")
            time.sleep(3)
        expect(not pending, f"all jobs terminal within {args.timeout}s ({len(pending)} pending)")
        expect(
            all(s == "COMPLETED" for s in final.values()),
            "every job submitted during the outage COMPLETED (none FAILED)",
        )

        print("4. after recovery")
        ready = client.get("/health/ready")
        expect(ready.status_code == 200, f"/health/ready 200 again ({ready.status_code})")
        r = submit(client, "sync")
        expect(r.status_code == 200, f"sync extraction works again ({r.status_code})")

    print(f"\nDRILL {'PASSED' if not failures else 'FAILED'} in {time.monotonic() - t0:.0f}s")
    return 0 if not failures else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://localhost:8000"))
    parser.add_argument("--sync-requests", type=int, default=4)
    parser.add_argument("--async-jobs", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=600)
    sys.exit(main(parser.parse_args()))
