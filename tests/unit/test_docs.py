"""Published API docs stay in step with the code (Phase 8, task 8.7)."""

from pathlib import Path

from docintel.domain.errors import ErrorCode
from docintel.schemas.catalog import render_catalog, warning_codes
from docintel.schemas.registry import REGISTRY

DOCS = Path(__file__).resolve().parents[2] / "doc" / "api"


def test_schema_catalog_is_up_to_date() -> None:
    committed = (DOCS / "schema-catalog.md").read_text(encoding="utf-8")
    assert committed == render_catalog(), (
        "doc/api/schema-catalog.md is stale: run `python scripts/gen_docs.py`"
    )


def test_every_error_code_is_documented() -> None:
    reference = (DOCS / "errors.md").read_text(encoding="utf-8")
    missing = [code.value for code in ErrorCode if f"`{code.value}`" not in reference]
    assert not missing, f"undocumented error codes in doc/api/errors.md: {missing}"


def test_catalog_lists_every_schema_and_its_rule_warnings() -> None:
    catalog = render_catalog()
    for spec in REGISTRY.values():
        assert f"## `{spec.schema_id}`" in catalog
    assert warning_codes(REGISTRY["invoice.v1"]) == [
        "DATE_IN_FUTURE",
        "DATE_TOO_OLD",
        "DUE_BEFORE_ISSUE",
        "LINE_ITEMS_SUM_MISMATCH",
        "TOTAL_MISMATCH",
    ]
    assert "| `line_items[].amount` | number |" in catalog
