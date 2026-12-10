"""llm_call_audit.attempt_id: a stable, globally unique id per model attempt.

Attempt numbers restart at 1 on every worker retry, so ``(job_id, attempt)`` is not unique, and
an audit-replay message delivered twice (SQS is at-least-once) would duplicate rows. A UUIDv7
generated when the attempt happens makes every replay an idempotent
``INSERT ... ON CONFLICT (attempt_id) DO NOTHING``.

Expand-only (implementation.md §8.2): existing rows get a server-generated value, and old code that
doesn't send attempt_id keeps working through the server default.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "llm_call_audit",
        sa.Column(
            "attempt_id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),  # built in since PostgreSQL 13
            nullable=False,
        ),
    )
    op.create_unique_constraint("uq_llm_call_audit_attempt_id", "llm_call_audit", ["attempt_id"])


def downgrade() -> None:
    op.drop_constraint("uq_llm_call_audit_attempt_id", "llm_call_audit", type_="unique")
    op.drop_column("llm_call_audit", "attempt_id")
