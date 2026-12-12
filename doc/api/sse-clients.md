# Live progress over Server-Sent Events

`GET /api/v1/jobs/{job_id}/stream` (`text/event-stream`) pushes a job's progress as it happens,
so there's no need to poll. It works for both async and sync jobs.

## Event format

```
retry: 3000                     <- sent immediately: reconnect delay hint (ms)

id: 41
event: stage
data: {"job_id":"…","stage":"UPLOADED","ts":"2026-12-12T09:18:30.1+00:00","size_bytes":183279,"mime_type":"application/pdf"}

id: 42
event: stage
data: {"job_id":"…","stage":"GEMINI_PROCESSING","ts":"…"}

: keep-alive                    <- comment every 15 s while nothing happens

id: 45
event: completed                <- or `failed`, with "error_code"; the server then closes the stream
data: {"job_id":"…","stage":"COMPLETED","ts":"…","result_url":"/api/v1/jobs/…"}
```

- `stage` values, in order: `UPLOADED`, `S3_STAGED`, `GEMINI_PROCESSING`, then `VALIDATED` and
  `COMPLETED`, or `FAILED`.
- On a transient failure an async job emits `RETRY_SCHEDULED` and later returns to
  `GEMINI_PROCESSING`. `REQUEUED` means the stuck-job reaper re-enqueued it.
- The terminal event carries **no result**. Fetch `result_url`, which is the normal job status
  endpoint. Events stay small, and the result has exactly one representation.
- Opening the stream on a finished job replays its events, then closes it.
- **Resuming:** every event has an `id`. Reconnect with `Last-Event-ID: <id>` to receive only
  later events. Browsers' `EventSource` does this automatically.
- A stream lasts at most 10 minutes. The server then sends a comment and closes, and the client
  reconnects with `Last-Event-ID`.

## JavaScript (browser): `EventSource`

```js
function follow(job, onStage) {
  return new Promise((resolve, reject) => {
    const es = new EventSource(job.stream_url); // reconnects + resends Last-Event-ID by itself
    es.addEventListener('stage', (e) => onStage(JSON.parse(e.data)));
    es.addEventListener('completed', async (e) => {
      es.close(); // otherwise EventSource reconnects after the server closes the stream
      const { result_url } = JSON.parse(e.data);
      resolve(await (await fetch(result_url)).json());
    });
    es.addEventListener('failed', (e) => {
      es.close();
      reject(new Error(JSON.parse(e.data).error_code));
    });
  });
}
```

> **Limitation:** `EventSource` cannot send custom headers. A job submitted **with**
> `X-Client-Id` is only visible to requests carrying it, so `EventSource` gets a `404`. For such
> jobs, either poll `status_url` with the header, or stream with `fetch` as shown below. The
> bundled web UI falls back to polling.

### `fetch` streaming (sends headers; browsers and Node 18+)

```js
async function followWithHeaders(job, headers, onEvent) {
  let lastId = null;
  for (;;) {
    const res = await fetch(job.stream_url, {
      headers: { ...headers, Accept: 'text/event-stream', ...(lastId && { 'Last-Event-ID': lastId }) },
    });
    if (!res.ok) throw new Error(`stream: HTTP ${res.status}`);
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buf = '';
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break; // server closed: terminal event seen, or 10-min limit -> reconnect
      buf += value;
      let cut;
      while ((cut = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, cut);
        buf = buf.slice(cut + 2);
        const ev = { event: 'message', data: '' };
        for (const line of frame.split('\n')) {
          if (line.startsWith('id: ')) lastId = line.slice(4);
          else if (line.startsWith('event: ')) ev.event = line.slice(7);
          else if (line.startsWith('data: ')) ev.data += line.slice(6);
        }
        if (!ev.data) continue; // retry hint or keep-alive comment
        const data = JSON.parse(ev.data);
        onEvent(ev.event, data);
        if (ev.event === 'completed' || ev.event === 'failed') return data;
      }
    }
  }
}
```

## Python: `httpx-sse`

```python
# pip install httpx httpx-sse
import json

import httpx
from httpx_sse import connect_sse

BASE = "https://docintel.example.com"
HEADERS = {"X-Client-Id": "acme-ap"}


def follow(job: dict) -> dict:
    """Stream a job's progress; return the final job status (with result)."""
    last_id = None
    with httpx.Client(base_url=BASE, headers=HEADERS, timeout=httpx.Timeout(10, read=30)) as client:
        while True:  # reconnect loop: the server ends streams after 10 min
            headers = {"Last-Event-ID": last_id} if last_id else {}
            try:
                with connect_sse(client, "GET", job["stream_url"], headers=headers) as source:
                    source.response.raise_for_status()
                    for sse in source.iter_sse():
                        last_id = sse.id or last_id
                        if not sse.data:
                            continue
                        data = json.loads(sse.data)
                        if sse.event == "stage":
                            print("stage:", data["stage"])
                        elif sse.event in ("completed", "failed"):
                            return client.get(data["result_url"]).json()
            except httpx.ReadTimeout:
                continue  # no keep-alive for 30 s: the connection is dead; resume


with open("invoice.pdf", "rb") as f:
    job = httpx.post(
        f"{BASE}/api/v1/extract",
        files={"file": ("invoice.pdf", f, "application/pdf")},
        data={"schema_id": "invoice.v1"},
        headers=HEADERS,
    ).json()
final = follow(job)
print(final["status"], final["result"]["data"]["total_amount"])
```

The 30 s read timeout is safe because the server sends a keep-alive comment every 15 s. A read
timeout therefore means the connection is dead, and the loop reconnects with `Last-Event-ID`.
For asyncio, use `httpx.AsyncClient` with `aconnect_sse` and `aiter_sse`.
