"""Golden-set evaluation (implementation.md §7.4, Phase 8 tasks 8.3/8.4).

Runs the production extraction pipeline over a labelled set and scores it: per-field exact match,
numeric tolerance, null-correctness, calibration (ECE), latency and cost. Exits non-zero when the
release gate fails: critical-field accuracy < 95 %, or a critical field > 1 pp below --baseline.

    # real Gemini (costs money: ~$0.003 per document; needs DOCINTEL_GEMINI_API_KEY in .env)
    docker compose run --rm live python scripts/eval_golden.py --out eval/reports/latest.json
    # harness smoke test, no provider calls (accuracy numbers are meaningless)
    docker compose run --rm --no-deps test python scripts/eval_golden.py --stub

The pipeline is called in-process, as in scripts/live_smoke.py: this measures the model + prompt +
validation, not the HTTP stack (k6 covers that, see loadtest/).
"""

import argparse
import asyncio
import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from docintel.domain.errors import DocIntelError
from docintel.evaluation import DocumentResult, build_report, gate
from docintel.extraction.factory import build_pipeline, create_client
from docintel.extraction.pipeline import Attempt, ExtractionPipeline
from docintel.logging import configure_logging
from docintel.schemas.registry import SchemaSpec, get_schema
from docintel.settings import Settings

FIELDS = (
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "vendor_name",
    "vendor_tax_id",
    "customer_name",
    "subtotal",
    "tax_amount",
    "total_amount",
)


async def _run_one(
    pipeline: ExtractionPipeline,
    spec: SchemaSpec,
    root: Path,
    label: dict[str, Any],
    deadline_s: float,
    gate_: asyncio.Semaphore,
) -> DocumentResult:
    document = (root / label["file"]).read_bytes()
    attempts: list[Attempt] = []
    async with gate_:
        start = time.perf_counter()
        try:
            outcome = await pipeline.run(
                document=document,
                mime_type=label["mime_type"],
                spec=spec,
                deadline=time.monotonic() + deadline_s,
                attempts=attempts,
            )
        except DocIntelError as exc:
            print(f"  {label['id']}: FAILED {type(exc).__name__}: {exc}")
            return DocumentResult(
                label["id"],
                None,
                error=type(exc).__name__,
                cost_usd=sum((a.cost_usd or Decimal(0) for a in attempts), Decimal(0)),
            )
    latency = int((time.perf_counter() - start) * 1000)
    models = ",".join(f"{a.model}:{a.outcome}" for a in attempts)
    print(f"  {label['id']}: {latency:,} ms validity={outcome.validity.adjusted} [{models}]")
    return DocumentResult(
        label["id"],
        outcome.data,
        latency_ms=latency,
        cost_usd=outcome.cost_usd,
        validity=outcome.validity.adjusted,
    )


# A one-shot CLI: blocking file I/O is fine, kept out of the coroutines for clarity.
def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(path: str, data: dict[str, Any]) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")


async def _extract_all(
    args: argparse.Namespace,
    settings: Settings,
    spec: SchemaSpec,
    root: Path,
    labels: list[dict[str, Any]],
) -> list[DocumentResult] | None:
    client = create_client(settings)
    if client is None and not settings.gemini_stub:
        print(
            "DOCINTEL_GEMINI_API_KEY is not set (add it to .env), or pass --stub.", file=sys.stderr
        )
        return None
    # The async worker's retry budget: an eval measures accuracy, not the sync deadline.
    pipeline = build_pipeline(settings, client, max_attempts=settings.retry_max_attempts_async)
    print(
        f"set={root} documents={len(labels)} model={settings.gemini_model}"
        f"{' (STUB)' if args.stub else ''} concurrency={args.concurrency}"
    )
    try:
        semaphore = asyncio.Semaphore(args.concurrency)
        return list(
            await asyncio.gather(
                *(
                    _run_one(pipeline, spec, root, label, settings.worker_job_deadline_s, semaphore)
                    for label in labels
                )
            )
        )
    finally:
        if client is not None:
            await client.aio.aclose()


async def main(args: argparse.Namespace) -> int:
    root = Path(args.set)
    labels_file = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    labels = [d for d in labels_file["documents"] if not args.only or d["id"] in args.only]
    spec = get_schema(labels_file["schema_id"])

    overrides: dict[str, Any] = {
        "db_password": "unused",
        "s3_bucket": "unused",
        "sqs_jobs_url": "u",
    }
    if args.stub:
        overrides |= {"gemini_stub": True, "gemini_stub_latency_ms": 50}
    settings = Settings(**overrides)
    configure_logging(settings.model_copy(update={"log_level": "WARNING"}))
    if args.rescore:
        # Re-score saved model outputs against the current labels: free (no provider calls).
        previous = _read_json(args.rescore)
        results = [
            DocumentResult(
                r["doc_id"],
                r["data"],
                error=r["error"],
                latency_ms=r["latency_ms"],
                cost_usd=Decimal(r["cost_usd"]),
                validity=r["validity"],
            )
            for r in previous["results"]
        ]
        print(f"rescoring {len(results)} saved results from {args.rescore}")
    else:
        results = await _extract_all(args, settings, spec, root, labels)
        if results is None:
            return 2

    report = build_report(
        labels,
        results,
        fields=FIELDS,
        critical_fields=spec.critical_fields,
        threshold=settings.confidence_threshold,
    ).as_dict()
    report["meta"] = {
        "set": str(root),
        "model": settings.gemini_model,
        "fallback_model": settings.gemini_fallback_model,
        "stub": args.stub,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rescored_from": args.rescore,
    }
    report["results"] = [  # raw outputs: lets --rescore re-score after a label fix, for free
        {
            "doc_id": r.doc_id,
            "data": r.data,
            "error": r.error,
            "latency_ms": r.latency_ms,
            "cost_usd": str(r.cost_usd),
            "validity": r.validity,
        }
        for r in results
    ]
    _print_report(report)

    baseline = _read_json(args.baseline) if args.baseline else None
    verdict = gate(report, baseline, critical_fields=spec.critical_fields)
    report["gate"] = {"passed": verdict.passed, "reasons": verdict.reasons}
    if args.out:
        _write_json(args.out, report)
        print(f"report: {args.out}")
    print("GATE: PASS" if verdict.passed else f"GATE: FAIL - {'; '.join(verdict.reasons)}")
    return 0 if verdict.passed or args.no_gate else 1


def _pct(value: float | None) -> str:
    return "  n/a " if value is None else f"{value:6.1%}"


def _print_report(r: dict[str, Any]) -> None:
    print(f"\ncritical-field accuracy  {_pct(r['critical_accuracy'])}   (gate >= 95 %)")
    print(f"all-field accuracy       {_pct(r['overall_accuracy'])}")
    print(f"null precision           {_pct(r['null_precision'])}   (absent fields left null)")
    print(f"presence recall          {_pct(r['presence_recall'])}   (present fields found)")
    print(f"line items exact         {_pct(r['line_items_accuracy'])}")
    print(f"ECE                      {r['ece']:.3f}")
    print(
        f"accuracy by confidence   >= threshold {_pct(r['high_confidence_accuracy'])}"
        f"   < threshold {_pct(r['low_confidence_accuracy'])}"
    )
    print(
        f"latency p50/p95          {r['latency_ms_p50']} / {r['latency_ms_p95']} ms"
        f"   cost ${r['total_cost_usd']}   failed docs {r['failed_documents']}"
    )
    print("\nfield                exact   +/-0.5%")
    for name, value in r["field_accuracy"].items():
        print(f"  {name:18} {_pct(value)}  {_pct(r['tolerant_accuracy'][name])}")
    if r["errors"]:
        print("\nerrors:")
        for e in r["errors"]:
            print(
                f"  {e['doc_id']:20} {e['field']:15} {e['outcome']:13}"
                f" want={e['expected']!r} got={e['got']!r} conf={e['confidence']}"
            )
    for e in r["line_item_errors"]:
        print(f"  {e['doc_id']:20} line_items      want={e['expected']} got={e['got']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--set", default="eval/golden/synthetic-v1")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--only", nargs="*", help="document ids to run (default: all)")
    parser.add_argument("--baseline", help="previous report JSON (regression gate)")
    parser.add_argument("--out", help="write the report JSON here")
    parser.add_argument("--stub", action="store_true", help="no provider calls (harness test)")
    parser.add_argument("--rescore", help="re-score the saved results of this report (free)")
    parser.add_argument("--no-gate", action="store_true", help="report only; always exit 0")
    sys.exit(asyncio.run(main(parser.parse_args())))
