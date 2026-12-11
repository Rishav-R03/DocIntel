"""Idempotency keys for clients without X-Client-Id.

The existing ``UNIQUE (client_id, idempotency_key)`` doesn't cover ``client_id IS NULL``: Postgres
treats NULLs as distinct, so two anonymous requests with the same key would both insert. A partial
unique index closes that gap without affecting jobs that carry no key at all.

(``UNIQUE NULLS NOT DISTINCT`` would be wrong here: it would also make every key-less job conflict
with every other key-less job.)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_jobs_idempotency_key_anonymous"


def upgrade() -> None:
    op.create_index(
        INDEX,
        "jobs",
        ["idempotency_key"],
        unique=True,
        postgresql_where=sa.text("client_id IS NULL AND idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="jobs")
