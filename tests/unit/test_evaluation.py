"""Golden-set scoring and the release gate (docintel/evaluation.py)."""

from decimal import Decimal
from typing import Any

import pytest

from docintel.evaluation import (
    DocumentResult,
    build_report,
    calibration,
    classify,
    gate,
    score_document,
    within_tolerance,
)

FIELDS = ("invoice_number", "currency", "due_date", "total_amount")
CRITICAL = ("invoice_number", "total_amount")


def cell(value: Any, confidence: float = 0.95) -> dict[str, Any]:
    return {"value": value, "confidence": confidence, "page": 1}


def label(doc_id: str, **expected: Any) -> dict[str, Any]:
    base = dict.fromkeys(FIELDS)
    return {"id": doc_id, "expected": base | expected, "line_item_amounts": ["10.00"]}


@pytest.mark.parametrize(
    ("field", "expected", "got", "outcome"),
    [
        ("vendor_name", "Acme  Corp", "ACME CORP", "match"),  # case and spacing ignored
        ("total_amount", "1487.50", 1487.5, "match"),  # float off the wire vs string label
        ("total_amount", "1487.50", "1487.51", "mismatch"),
        ("due_date", None, None, "true_null"),
        ("due_date", None, "2026-01-01", "hallucination"),
        ("currency", "USD", None, "false_null"),
    ],
)
def test_classify(field: str, expected: Any, got: Any, outcome: str) -> None:
    assert classify(field, expected, got) == outcome


def test_numeric_tolerance_is_relative_for_money_only() -> None:
    assert within_tolerance("total_amount", "1000.00", "1004.00")  # 0.4 %
    assert not within_tolerance("total_amount", "1000.00", "1006.00")
    assert not within_tolerance("invoice_number", "A1", "A2")
    assert within_tolerance("due_date", None, None)
    assert not within_tolerance("due_date", None, "2026-01-01")


def test_failed_extraction_scores_every_field_as_null() -> None:
    scores = score_document(
        label("d", invoice_number="X", total_amount="5.00"),
        DocumentResult("d", None, error="ExtractionTimeoutError"),
        FIELDS,
    )
    outcomes = {s.field: s.outcome for s in scores}
    assert outcomes == {
        "invoice_number": "false_null",
        "currency": "true_null",
        "due_date": "true_null",
        "total_amount": "false_null",
    }


def test_calibration_measures_confidence_against_accuracy() -> None:
    labels = [label(f"d{i}", invoice_number="X") for i in range(4)]
    results = [  # confidence 0.95 but only half right: ECE ~ 0.45
        DocumentResult(f"d{i}", {"invoice_number": cell("X" if i % 2 else "Y")}) for i in range(4)
    ]
    scores = [
        s for lb, r in zip(labels, results, strict=True) for s in score_document(lb, r, FIELDS)
    ]
    ece, bins = calibration(scores)
    assert ece == pytest.approx(0.45)
    assert [(b.count, b.accuracy) for b in bins] == [(4, 0.5)]


def test_report_aggregates_and_lists_errors() -> None:
    labels = [
        label("a", invoice_number="A-1", currency="EUR", total_amount="10.00"),
        label("b", invoice_number="B-1", total_amount="20.00"),
    ]
    results = [
        DocumentResult(
            "a",
            {
                "invoice_number": cell("A-1"),
                "currency": cell("EUR"),
                "due_date": cell(None, 0.1),
                "total_amount": cell(10.0),
                "line_items": [{"amount": cell(10.0)}],
            },
            latency_ms=1000,
            cost_usd=Decimal("0.002"),
        ),
        DocumentResult(
            "b",
            {
                "invoice_number": cell("B-1"),
                "currency": cell("USD", 0.4),  # hallucinated, low confidence
                "total_amount": cell(21.0),  # wrong
                "line_items": [],
            },
            latency_ms=3000,
            cost_usd=Decimal("0.003"),
        ),
    ]
    report = build_report(labels, results, fields=FIELDS, critical_fields=CRITICAL, threshold=0.7)
    assert report.critical_accuracy == 0.75
    assert report.field_accuracy["total_amount"] == 0.5
    assert report.null_precision == 0.6667  # a.due_date, b.due_date ok; b.currency invented
    assert report.presence_recall == 1.0
    assert report.line_items_accuracy == 0.5
    assert report.line_item_errors == [{"doc_id": "b", "expected": ["10.00"], "got": []}]
    assert report.total_cost_usd == "0.005"
    assert report.latency_ms_p95 == 3000
    assert {(e.doc_id, e.field) for e in report.errors} == {
        ("b", "currency"),
        ("b", "total_amount"),
    }


def test_gate_checks_absolute_floor_and_regression_on_critical_fields_only() -> None:
    now = {"critical_accuracy": 0.97, "field_accuracy": {"total_amount": 0.97, "currency": 0.5}}
    assert gate(now, None, critical_fields=CRITICAL).passed

    low = {"critical_accuracy": 0.9, "field_accuracy": {}}
    assert gate(low, None, critical_fields=CRITICAL).reasons == ["critical_accuracy 0.9 < 0.95"]

    baseline = {"field_accuracy": {"total_amount": 0.99, "currency": 0.9}}
    result = gate(now, baseline, critical_fields=CRITICAL)
    assert not result.passed  # total_amount dropped 2 pp; currency (non-critical) is ignored
    assert result.reasons == ["total_amount: 99.00% -> 97.00% (2.0 pp drop)"]
