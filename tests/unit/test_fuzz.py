"""Fuzzing the two components that parse attacker-controlled bytes.

Invariant: for ANY input, the outcome is success or a documented ``DocIntelError`` (a 4xx with a
stable code), never another exception (an unhandled 500 an attacker can trigger at will), and
never a hang. Fixed seeds make every failure reproducible.
"""

import contextlib
import io
import random
import time
from collections.abc import Iterator

import pytest

from docintel.domain.errors import DocIntelError
from docintel.ingestion.inspect import inspect_document
from docintel.ingestion.upload import read_upload
from tests.helpers import StreamingRequest, make_image, make_pdf, multipart_body

ITERATIONS = 150


def _mutate(rng: random.Random, data: bytes) -> bytes:
    buf = bytearray(data)
    for _ in range(rng.randint(1, 8)):
        op = rng.choice(("flip", "insert", "delete", "truncate", "duplicate"))
        if not buf:
            break
        pos = rng.randrange(len(buf))
        if op == "flip":
            buf[pos] = rng.randrange(256)
        elif op == "insert":
            buf[pos:pos] = rng.randbytes(rng.randint(1, 64))
        elif op == "delete":
            del buf[pos : pos + rng.randint(1, 64)]
        elif op == "truncate":
            del buf[pos:]
        else:
            buf[pos:pos] = buf[max(0, pos - 32) : pos]
    return bytes(buf)


def _chunks(rng: random.Random, data: bytes) -> Iterator[bytes]:
    """Random chunk boundaries: parsers must not depend on where the network splits the body."""
    i = 0
    while i < len(data):
        step = rng.randint(1, 4096)
        yield data[i : i + step]
        i += step


@pytest.mark.parametrize("seed", range(3))
async def test_multipart_parser_never_crashes(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible fuzzing, not cryptography
    seeds = [
        multipart_body(
            fields={"schema_id": "invoice.v1"}, file=("a.pdf", "application/pdf", [make_pdf(1)])
        ),
        multipart_body(
            fields={"schema_id": "x", "options": "{}"}, file=("b.png", None, [make_image("PNG")])
        ),
    ]
    for _ in range(ITERATIONS):
        body = _mutate(rng, rng.choice(seeds))
        req = StreamingRequest(_chunks(rng, body))
        started = time.perf_counter()
        try:
            upload = await read_upload(req.request, max_file_bytes=64 * 1024, spool_bytes=4096)
            upload.close()
        except DocIntelError:
            pass  # documented 4xx: fine
        assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    ("seed", "mime"),
    [(0, "application/pdf"), (1, "application/pdf"), (2, "image/png"), (3, "image/jpeg")],
)
def test_document_inspection_never_crashes(seed: int, mime: str) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible fuzzing, not cryptography
    original = {
        "application/pdf": make_pdf(3),
        "image/png": make_image("PNG"),
        "image/jpeg": make_image("JPEG"),
    }[mime]
    for _ in range(ITERATIONS):
        data = _mutate(rng, original)
        started = time.perf_counter()
        with contextlib.suppress(DocIntelError):  # documented 4xx: fine
            inspect_document(io.BytesIO(data), mime, max_pages=50, max_image_pixels=50_000_000)
        assert time.perf_counter() - started < 2.0
