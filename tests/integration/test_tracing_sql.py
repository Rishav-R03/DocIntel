"""SQL spans on our SQLAlchemy version, against real Postgres.

Guards the deliberate ``skip_dep_check`` in docintel.tracing.instrument_engine: the OTel
instrumentation declares "sqlalchemy < 2.1" while we run 2.1.x. If a future release breaks the
cursor-execute hooks, this test fails instead of traces silently losing their SQL.
"""

import asyncio
from collections.abc import Iterator

import pytest
from opentelemetry import trace
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from docintel import tracing
from docintel.persistence.db import create_engine
from docintel.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
def exporter() -> Iterator[InMemorySpanExporter]:
    current = trace.get_tracer_provider()
    provider = current if isinstance(current, TracerProvider) else TracerProvider()
    if provider is not current:
        trace.set_tracer_provider(provider)
    memory = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    previous = tracing._state["provider"]
    tracing._state["provider"] = provider
    SQLAlchemyInstrumentor().uninstrument()  # singleton: start from a clean slate
    yield memory
    SQLAlchemyInstrumentor().uninstrument()
    tracing._state["provider"] = previous


def test_sql_statements_become_child_spans(
    db_settings: Settings, exporter: InMemorySpanExporter
) -> None:
    async def go() -> int:
        engine = create_engine(db_settings, role="test", poolclass=NullPool)  # instruments it
        try:
            with tracing.tracer().start_as_current_span("job"):
                async with engine.connect() as conn:
                    return int((await conn.execute(text("SELECT count(*) FROM jobs"))).scalar_one())
        finally:
            await engine.dispose()

    asyncio.run(go())
    spans = exporter.get_finished_spans()
    [parent] = [s for s in spans if s.name == "job"]
    sql = [s for s in spans if s.attributes and s.attributes.get("db.system") == "postgresql"]
    assert sql, f"no SQL spans recorded: {[s.name for s in spans]}"
    assert all(s.parent is not None and s.parent.span_id == parent.context.span_id for s in sql)
    assert any("SELECT count(*) FROM jobs" in str(s.attributes.get("db.statement")) for s in sql)
