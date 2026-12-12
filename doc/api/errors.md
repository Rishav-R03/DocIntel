# Error-code reference

Every error is returned as [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)
`application/problem+json`:

```json
{
  "type": "urn:docintel:error:sync_capacity_exhausted",
  "title": "Synchronous capacity exhausted",
  "status": 429,
  "detail": "…human-readable, may change…",
  "instance": "/api/v1/extract",
  "code": "SYNC_CAPACITY_EXHAUSTED",
  "request_id": "9f2c…"
}
```

**Switch on `code`, never on `title` or `detail`.** Codes are stable within `/api/v1`, and new
ones may be added, so treat an unknown code by its HTTP status class. `400` validation errors
also carry `errors: [{loc, msg, type}]`. A failed async job reports the same codes in its
`error.code` field.

| Code | HTTP | Meaning | What to do |
|---|---|---|---|
| `INVALID_REQUEST` | 400 | Malformed request: missing `file`/`schema_id`, unknown form field, bad header value, `Idempotency-Key` on a sync request. | Fix the request. Don't retry. |
| `NOT_FOUND` | 404 | No such route. | Check the URL and the `/api/v1` prefix. |
| `JOB_NOT_FOUND` | 404 | Unknown job id, **or** the job belongs to another `X-Client-Id`. | Send the same `X-Client-Id` the job was submitted with. |
| `METHOD_NOT_ALLOWED` | 405 | Wrong HTTP method. | — |
| `IDEMPOTENCY_KEY_REUSED` | 409 | The key was already used for a *different* document or schema. | Use a new key per distinct submission. |
| `PAYLOAD_TOO_LARGE` | 413 | File over 25 MB. The connection is closed. | Split or compress the document. |
| `UNSUPPORTED_MEDIA_TYPE` | 415 | Content is not PDF, PNG or JPEG (detected from the bytes, not the extension). | Convert the document. |
| `SCHEMA_NOT_FOUND` | 422 | Unknown `schema_id`. The detail lists the valid ones. | See `GET /api/v1/schemas`. |
| `PDF_ENCRYPTED` | 422 | Password-protected PDF. | Remove the password, then resubmit. |
| `PAGE_LIMIT_EXCEEDED` | 422 | More pages than the schema allows (50 by default). | Split the document. |
| `IMAGE_TOO_LARGE` | 422 | Image above 50 megapixels. | Downscale (300 dpi is plenty). |
| `DOCUMENT_UNREADABLE` | 422 | Corrupt or truncated file. | Re-export the document. |
| `SYNC_CAPACITY_EXHAUSTED` | 429 | All sync slots on this instance are busy. Includes `Retry-After: 2`. | Retry after the delay, or submit with `mode=async`. |
| `HTTP_ERROR` | 4xx | Another protocol-level error. | Check `status` and `detail`. |
| `INTERNAL_ERROR` | 500 | Unexpected server error. It is logged and alarmed. | Retry once. If it persists, report the `request_id`. |
| `NOT_IMPLEMENTED` | 501 | Reserved for features not yet available. | — |
| `EXTRACTION_FAILED` | 502 | The AI provider rejected the request in a way retrying won't fix, or the model did not complete. | Retry once with `mode=async`. If it repeats, report the `request_id`. |
| `SCHEMA_VALIDATION_FAILED` | 502 | The model's output didn't match the schema, even after an automatic repair attempt. | Retry once. Persistent failures point at an unusual document. |
| `OUTPUT_TRUNCATED` | 502 | The model ran out of output tokens, even after an automatic extension. Typical of very long line-item tables. | Split the document. |
| `DEPENDENCY_UNAVAILABLE` | 503 | Database, storage or queue unavailable. Includes `Retry-After: 5`. Completed results stay readable from a backup copy (`X-Served-From: result-copy`). | Retry with backoff. |
| `UPSTREAM_UNAVAILABLE` | 503 | AI provider overloaded or down; the circuit breaker is open. Includes `Retry-After: 10`. Async jobs are not lost: they wait in the queue. | Retry with backoff, or use async. |
| `EXTRACTION_TIMEOUT` | 504 | Sync extraction didn't finish within 30 s (all retries and the fallback model included). | Resubmit with `mode=async`. |

### Codes that appear only on failed async jobs

Both come from the stuck-job reaper. Neither is retried server-side, so resubmit the document.

| Code | Meaning |
|---|---|
| `PROCESSING_ABANDONED` | Processing started but stopped without a result for over 30 minutes. A worker most likely crashed mid-job. |
| `STUCK_EXPIRED` | The job was never picked up (its queue message was lost) and stayed unrecoverable past the roughly 20-hour recovery window. |
