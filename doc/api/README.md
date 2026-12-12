# DocIntel API guide

For developers integrating with DocIntel: send a PDF or image, get back validated, structured
data with a confidence score for every field.

| Reference | What it covers |
|---|---|
| This guide | Concepts, the request flow, retries, limits |
| [errors.md](errors.md) | Every error `code`, its HTTP status, and what to do about it |
| [schema-catalog.md](schema-catalog.md) | The fields each `schema_id` returns (generated from code) |
| [sse-clients.md](sse-clients.md) | Live progress over Server-Sent Events: JavaScript and Python clients |
| `GET /docs`, `GET /openapi.json` | Interactive reference / machine-readable contract |

## Base URL and versioning

All endpoints live under `/api/v1`. Breaking changes ship under a new prefix (`/api/v2`).
Additive changes, such as new optional response fields, new schemas or new warning codes, can
ship within v1. Ignore unknown fields rather than failing on them.

## Headers

| Header | Direction | Purpose |
|---|---|---|
| `X-Client-Id` | request, optional | Your tenant or application id (1–128 chars of `[A-Za-z0-9._:-]`). A job submitted with it is only visible to requests carrying the same value; other callers get `404`. |
| `Idempotency-Key` | request, optional, async only | Makes `mode=async` submissions safe to retry (see [Idempotency](#idempotency)). |
| `X-Request-Id` | both | Echoed back on every response (generated if absent). Quote it in support requests: it ties together logs, traces and the audit trail. |
| `Location` | response | The job's status URL. |
| `Retry-After` | response | Seconds to wait, on `429` and `503`. |

## Two modes

```
POST /api/v1/extract?mode=sync    -> 200 with the result        (small documents, a user waiting)
POST /api/v1/extract?mode=async   -> 202 with a job to follow   (default; batch, large documents)
```

The body is `multipart/form-data` with two fields:

- `file`: PDF, PNG or JPEG, up to 25 MB and 50 pages. The type is detected from the content,
  not the file name.
- `schema_id`: for example `invoice.v1`. See `GET /api/v1/schemas`.

Any other form field is rejected with `400 INVALID_REQUEST`.

**Sync** answers within the 30 s deadline or returns an error. Capacity is bounded, so under
load sync returns `429 SYNC_CAPACITY_EXHAUSTED` with `Retry-After`; when that happens, retry
or switch to async. Expect a few seconds for a 3-page document.

**Async** returns immediately. A worker extracts in the background, retrying transient provider
failures for up to about 20 hours. Follow the job by **polling** `GET /api/v1/jobs/{job_id}`
(every 2–5 s is plenty) or by **streaming** `GET /api/v1/jobs/{job_id}/stream`.

### Example: async with curl

```bash
curl -s -X POST "$BASE/api/v1/extract?mode=async" \
  -H "X-Client-Id: acme-ap" -H "Idempotency-Key: inv-2026-0417" \
  -F file=@invoice.pdf -F schema_id=invoice.v1
# 202 {"job_id": "…", "status": "STAGED", "status_url": "/api/v1/jobs/…", "stream_url": "/api/v1/jobs/…/stream"}

curl -s "$BASE/api/v1/jobs/$JOB_ID" -H "X-Client-Id: acme-ap"
# {"status": "COMPLETED", "result": {"data": {…}, "document_validity_score": 0.97, …}, …}
```

### Example: sync with Python

```python
import httpx

with open("invoice.pdf", "rb") as f:
    r = httpx.post(
        f"{BASE}/api/v1/extract",
        params={"mode": "sync"},
        files={"file": ("invoice.pdf", f, "application/pdf")},
        data={"schema_id": "invoice.v1"},
        headers={"X-Client-Id": "acme-ap"},
        timeout=40,  # above the server's 30 s deadline, so the server's answer wins
    )
if r.status_code == 429:
    ...  # wait r.headers["Retry-After"] seconds, or resubmit with mode=async
r.raise_for_status()
result = r.json()
total = result["data"]["total_amount"]  # {"value": "1487.50", "confidence": 0.98, "page": 1}
```

## Job lifecycle

`status` moves `RECEIVED → STAGED → PROCESSING → VALIDATING → COMPLETED | FAILED`. Only
`COMPLETED` and `FAILED` are final. A failed job carries `error: {code, detail}`, using the same
codes as [errors.md](errors.md). A completed job carries `result`.

## Reading a result

```jsonc
{
  "document_validity_score": 0.97,    // 0-1: model self-assessment × rule penalties × critical-field confidence
  "model_reported_validity": 0.99,    // the model's raw self-assessment
  "data": {                            // shape: see schema-catalog.md
    "invoice_number": {"value": "INV-2026-0417", "confidence": 0.98, "page": 1},
    "due_date":       {"value": null, "confidence": 0.1, "page": null}
  },
  "warnings": [{"code": "TOTAL_MISMATCH", "field": "total_amount", "detail": "subtotal + tax = 1487.50, total = 1478.50"}],
  "low_confidence_fields": ["vendor_tax_id"],  // present, but below 0.7 confidence
  "missing_fields": ["due_date"],              // not in the document
  "usage": {"input_tokens": 1850, "output_tokens": 650, "thinking_tokens": 0, "estimated_cost_usd": "0.0024"}
}
```

A suggested review policy:

- **Auto-accept** when `document_validity_score ≥ 0.9`, `warnings` is empty and no critical field
  appears in `low_confidence_fields`.
- **Human review** otherwise. Show the reviewer the `warnings`, and use `page` to jump to the
  source.
- **Reject** when the score is below 0.3. This usually means the document isn't of the
  requested type (for example, a letter sent as `invoice.v1`).

Amounts are decimal strings, so parse them with a decimal type, never a float. Dates are
`YYYY-MM-DD`. Currencies are ISO 4217 codes.

## Idempotency

Send `Idempotency-Key` on async submissions you might retry, such as after a timeout or a
dropped connection:

- **Same key, same document and schema:** the original job is returned with
  `Idempotent-Replayed: true`, and no duplicate work or charge occurs.
- **Same key, different document:** `409 IDEMPOTENCY_KEY_REUSED`. This is a client bug, and is
  refused loudly.

Keys are scoped per `X-Client-Id`. Sync requests reject the header: a sync retry is simply a
new request.

## Retries

| Status | Retry? |
|---|---|
| `400`, `404`, `409`, `413`, `415`, `422` | No: fix the request. |
| `429` | Yes, after `Retry-After`. Or use async. |
| `503` | Yes, after `Retry-After`, with exponential backoff and jitter. |
| `502`, `504` | Once at most for sync. Then use async, which retries server-side with a much larger budget. |

## Limits

| Limit | Value |
|---|---|
| File size | 25 MB |
| Pages | 50 (per schema; see the catalog) |
| Image size | 50 megapixels |
| Sync deadline | 30 s |
| Stream duration | 10 min, then reconnect with `Last-Event-ID` |
| Result retention | 90 days |

## Health

`GET /health/live` (process up) and `GET /health/ready` (dependencies reachable) are for load
balancers. `ready` reports `version`, which is the deployed git SHA.
