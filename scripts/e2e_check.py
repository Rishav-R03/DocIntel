"""End-to-end check against a DEPLOYED environment (the staging gate in deploy.yml).

Exercises the real path, real Gemini included: readiness -> schemas -> async submit with an
Idempotency-Key -> idempotent replay -> worker completes the job -> known values extracted
-> one sync extraction. Costs well under $0.01 per run. Exit code 0 = pass.

    uv run python scripts/e2e_check.py --base-url https://api.staging.example.com
"""

import argparse
import json
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from live_smoke import EXPECTED, render_invoice  # same synthetic invoice

TERMINAL = {"COMPLETED", "FAILED"}


class CheckFailedError(Exception):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailedError(message)
    print(f"  ok  {message}")


def field_value(result: dict[str, Any], name: str) -> Any:
    field = (result.get("data") or {}).get(name) or {}
    return field.get("value")


def run(base_url: str, timeout_s: float, sync: bool) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:12]
    headers = {"X-Client-Id": f"e2e-{run_id}", "X-Request-Id": f"e2e-{run_id}"}
    document = render_invoice()
    summary: dict[str, Any] = {"run_id": run_id}

    with httpx.Client(base_url=base_url, headers=headers, timeout=60) as client:
        ready = client.get("/health/ready")
        check(ready.status_code == 200, f"readiness 200 (got {ready.status_code})")
        checks = ready.json().get("checks", {})
        down = sorted(name for name, c in checks.items() if c.get("status") != "ok")
        check(not down, f"all dependencies healthy (down: {down or 'none'})")

        schemas = {s["schema_id"] for s in client.get("/api/v1/schemas").json()}
        check("invoice.v1" in schemas, "invoice.v1 schema registered")

        def submit() -> httpx.Response:
            return client.post(
                "/api/v1/extract",
                headers={"Idempotency-Key": f"e2e-{run_id}"},
                data={"schema_id": "invoice.v1"},
                files={"file": ("invoice.png", document, "image/png")},
            )

        first, replay = submit(), submit()
        check(first.status_code == 202, f"async submit 202 (got {first.status_code})")
        job_id = first.json()["job_id"]
        check(replay.json().get("job_id") == job_id, "idempotent replay returns the same job")
        check(replay.headers.get("Idempotent-Replayed") == "true", "replay is flagged")
        summary["job_id"] = job_id

        started = time.monotonic()
        job: dict[str, Any] = {}
        while time.monotonic() - started < timeout_s:
            job = client.get(f"/api/v1/jobs/{job_id}").json()
            if job.get("status") in TERMINAL:
                break
            time.sleep(3)
        summary["async_seconds"] = round(time.monotonic() - started, 1)
        check(
            job.get("status") == "COMPLETED",
            f"job COMPLETED (got {job.get('status')}, error {job.get('error')})",
        )
        result = job.get("result") or {}
        total = field_value(result, "total_amount")
        check(
            total is not None and Decimal(str(total)) == Decimal(EXPECTED["total_amount"]),
            f"total_amount = {EXPECTED['total_amount']} (got {total})",
        )
        summary["async_cost_usd"] = (result.get("usage") or {}).get("estimated_cost_usd")

        if sync:
            response = client.post(
                "/api/v1/extract?mode=sync",
                data={"schema_id": "invoice.v1"},
                files={"file": ("invoice.png", document, "image/png")},
            )
            check(response.status_code == 200, f"sync extraction 200 (got {response.status_code})")
            got = field_value(response.json(), "invoice_number")
            check(got == EXPECTED["invoice_number"], f"invoice_number extracted (got {got})")
            summary["sync_ms"] = (response.json().get("timings_ms") or {}).get("total_ms")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--timeout", type=float, default=180, help="seconds to wait for the job")
    parser.add_argument("--skip-sync", action="store_true")
    args = parser.parse_args()
    print(f"e2e against {args.base_url}")
    try:
        summary = run(args.base_url.rstrip("/"), args.timeout, sync=not args.skip_sync)
    except (CheckFailedError, httpx.HTTPError, KeyError, ValueError) as exc:
        print(f"FAIL {type(exc).__name__}: {exc}")
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
