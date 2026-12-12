"""Golden-set scoring (implementation.md §7.4): exact match, numeric tolerance, null-correctness,
confidence calibration, and the release gate on critical fields.

Pure functions over (expected labels, extracted data) so the scoring itself is unit-tested and
free; scripts/eval_golden.py does the (paid) model calls and feeds the results in here.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

MONEY_FIELDS = frozenset({"subtotal", "tax_amount", "total_amount"})
NUMERIC_TOLERANCE = Decimal("0.005")  # relative: 0.5 %, for "close but not exact" amounts
CALIBRATION_BINS = 10

Outcome = Literal["match", "mismatch", "false_null", "hallucination", "true_null"]


def normalise(field_name: str, value: Any) -> Any:
    """Compare what a reviewer would compare: amounts at cents, text case- and space-insensitive."""
    if value is None:
        return None
    if field_name in MONEY_FIELDS:
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except InvalidOperation:
            return str(value)
    return " ".join(str(value).split()).casefold()


def classify(field_name: str, expected: Any, got: Any) -> Outcome:
    want, have = normalise(field_name, expected), normalise(field_name, got)
    if want is None:
        return "true_null" if have is None else "hallucination"
    if have is None:
        return "false_null"
    return "match" if want == have else "mismatch"


def within_tolerance(field_name: str, expected: Any, got: Any) -> bool:
    want, have = normalise(field_name, expected), normalise(field_name, got)
    if want is None or have is None:
        return want is have
    if field_name in MONEY_FIELDS and isinstance(want, Decimal) and isinstance(have, Decimal):
        return abs(want - have) <= max(Decimal("0.01"), abs(want) * NUMERIC_TOLERANCE)
    return bool(want == have)


@dataclass(frozen=True)
class FieldScore:
    doc_id: str
    field: str
    expected: Any
    got: Any
    confidence: float | None
    outcome: Outcome
    tolerant_match: bool

    @property
    def correct(self) -> bool:
        return self.outcome in ("match", "true_null")


@dataclass(frozen=True)
class DocumentResult:
    doc_id: str
    data: Mapping[str, Any] | None  # extracted fields ({"value", "confidence", ...}); None: failed
    error: str | None = None
    latency_ms: int = 0
    cost_usd: Decimal = Decimal(0)
    validity: float | None = None


def score_document(
    label: Mapping[str, Any], result: DocumentResult, fields: Sequence[str]
) -> list[FieldScore]:
    """A failed extraction scores every field as if the model returned nothing (null)."""
    out = []
    for name in fields:
        cell = (result.data or {}).get(name) or {}
        got, confidence = cell.get("value"), cell.get("confidence")
        expected = label["expected"][name]
        out.append(
            FieldScore(
                doc_id=result.doc_id,
                field=name,
                expected=expected,
                got=got,
                confidence=float(confidence) if confidence is not None else None,
                outcome=classify(name, expected, got),
                tolerant_match=within_tolerance(name, expected, got),
            )
        )
    return out


def line_item_amounts(result: DocumentResult) -> list[Any]:
    items = (result.data or {}).get("line_items") or []
    return [normalise("total_amount", (li.get("amount") or {}).get("value")) for li in items]


def line_items_match(label: Mapping[str, Any], result: DocumentResult) -> bool:
    want = [normalise("total_amount", a) for a in label.get("line_item_amounts", [])]
    return want == line_item_amounts(result)


@dataclass(frozen=True)
class CalibrationBin:
    lower: float
    upper: float
    count: int
    mean_confidence: float
    accuracy: float


def calibration(scores: Iterable[FieldScore]) -> tuple[float, list[CalibrationBin]]:
    """Expected calibration error over fields that are present in the document: does a
    confidence of 0.9 mean "right 90 % of the time"? Absent fields are excluded (their confidence
    describes absence, which null-correctness measures)."""
    rows = [
        (s.confidence, s.correct)
        for s in scores
        if s.confidence is not None and s.expected is not None
    ]
    if not rows:
        return 0.0, []
    bins: list[CalibrationBin] = []
    ece = 0.0
    for i in range(CALIBRATION_BINS):
        lo, hi = i / CALIBRATION_BINS, (i + 1) / CALIBRATION_BINS
        members = [r for r in rows if lo <= r[0] < hi or (i == CALIBRATION_BINS - 1 and r[0] == hi)]
        if not members:
            continue
        conf = sum(r[0] for r in members) / len(members)
        acc = sum(r[1] for r in members) / len(members)
        ece += abs(acc - conf) * len(members) / len(rows)
        bins.append(CalibrationBin(lo, hi, len(members), round(conf, 4), round(acc, 4)))
    return round(ece, 4), bins


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


@dataclass
class Report:
    documents: int
    failed_documents: int
    critical_accuracy: float | None
    field_accuracy: dict[str, float | None]
    tolerant_accuracy: dict[str, float | None]
    overall_accuracy: float | None
    null_precision: float | None  # of fields absent from the document: returned null
    presence_recall: float | None  # of fields present in the document: returned a value
    line_items_accuracy: float | None
    ece: float
    calibration: list[CalibrationBin]
    low_confidence_accuracy: float | None  # below the review threshold: should be visibly worse
    high_confidence_accuracy: float | None
    latency_ms_p50: int | None
    latency_ms_p95: int | None
    total_cost_usd: str
    errors: list[FieldScore] = field(default_factory=list)
    line_item_errors: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _percentile(values: Sequence[int], q: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def build_report(
    labels: Sequence[Mapping[str, Any]],
    results: Sequence[DocumentResult],
    *,
    fields: Sequence[str],
    critical_fields: Sequence[str],
    threshold: float,
) -> Report:
    by_id = {r.doc_id: r for r in results}
    scores: list[FieldScore] = []
    line_errors: list[dict[str, Any]] = []
    line_total = 0
    for label in labels:
        result = by_id.get(label["id"]) or DocumentResult(label["id"], None, error="not run")
        scores.extend(score_document(label, result, fields))
        if label.get("is_invoice", True):
            line_total += 1
            if not line_items_match(label, result):
                line_errors.append(
                    {
                        "doc_id": label["id"],
                        "expected": label.get("line_item_amounts", []),
                        "got": [
                            str(a) if a is not None else None for a in line_item_amounts(result)
                        ],
                    }
                )

    def acc(selected: list[FieldScore], *, tolerant: bool = False) -> float | None:
        ok = sum(s.tolerant_match if tolerant else s.correct for s in selected)
        return _ratio(ok, len(selected))

    critical = [s for s in scores if s.field in critical_fields]
    absent = [s for s in scores if s.expected is None]
    present = [s for s in scores if s.expected is not None]
    rated = [s for s in present if s.confidence is not None]
    ece, bins = calibration(scores)
    latencies = [r.latency_ms for r in results if r.error is None]
    return Report(
        documents=len(labels),
        failed_documents=sum(1 for r in results if r.error is not None),
        critical_accuracy=acc(critical),
        field_accuracy={f: acc([s for s in scores if s.field == f]) for f in fields},
        tolerant_accuracy={
            f: acc([s for s in scores if s.field == f], tolerant=True) for f in fields
        },
        overall_accuracy=acc(scores),
        null_precision=_ratio(sum(s.outcome == "true_null" for s in absent), len(absent)),
        presence_recall=_ratio(sum(s.got is not None for s in present), len(present)),
        line_items_accuracy=_ratio(line_total - len(line_errors), line_total),
        ece=ece,
        calibration=bins,
        low_confidence_accuracy=acc([s for s in rated if (s.confidence or 0) < threshold]),
        high_confidence_accuracy=acc([s for s in rated if (s.confidence or 0) >= threshold]),
        latency_ms_p50=_percentile(latencies, 0.5),
        latency_ms_p95=_percentile(latencies, 0.95),
        total_cost_usd=str(sum((r.cost_usd for r in results), Decimal(0))),
        errors=[s for s in scores if not s.correct],
        line_item_errors=line_errors,
    )


@dataclass(frozen=True)
class GateResult:
    passed: bool
    reasons: list[str]


def gate(
    report: Mapping[str, Any],
    baseline: Mapping[str, Any] | None,
    *,
    critical_fields: Sequence[str],
    min_critical: float = 0.95,
    max_drop_pp: float = 1.0,
) -> GateResult:
    """Release gate (§3.6 / §7.4): critical-field accuracy >= 95 %, and no critical field more than
    ``max_drop_pp`` percentage points worse than the baseline (the last accepted report on main)."""
    reasons: list[str] = []
    crit = report.get("critical_accuracy")
    if crit is None or crit < min_critical:
        reasons.append(f"critical_accuracy {crit} < {min_critical}")
    if baseline is not None:
        for name in critical_fields:
            now = report["field_accuracy"].get(name)
            before = baseline.get("field_accuracy", {}).get(name)
            if before is None or now is None:
                continue
            drop_pp = (before - now) * 100
            if drop_pp > max_drop_pp:
                reasons.append(f"{name}: {before:.2%} -> {now:.2%} ({drop_pp:.1f} pp drop)")
    return GateResult(passed=not reasons, reasons=reasons)
