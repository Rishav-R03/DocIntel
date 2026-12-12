"""Regenerate generated API docs (currently doc/api/schema-catalog.md).

    docker compose run --rm --no-deps test python scripts/gen_docs.py

tests/unit/test_docs.py fails CI when the committed output is stale.
"""

import sys
from pathlib import Path

from docintel.schemas.catalog import render_catalog

CATALOG = Path("doc/api/schema-catalog.md")


def main() -> int:
    CATALOG.parent.mkdir(parents=True, exist_ok=True)
    CATALOG.write_text(render_catalog(), encoding="utf-8", newline="\n")
    print(f"wrote {CATALOG}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
