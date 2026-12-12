# Load tests (k6)

These implement the performance plan in implementation.md §7.5. Everything runs in pinned
containers (`grafana/k6:1.3.0`); nothing is installed on the host.

| Script | Scenario | Pass criteria (thresholds) |
|---|---|---|
| `scenarios.js` `SCENARIO=baseline` | 5 RPS sync, 3-page PDF, 10 min | sync p95 < 4 s; service overhead p95 < 1 s; 0 5xx; 0 429 |
| `scenarios.js` `SCENARIO=peak` | 7.5 RPS: 70 % async / 30 % sync, 10 min | sync p95 < 4 s; async completion p95 < 60 s; 0 5xx |
| `scenarios.js` `SCENARIO=spike` | 0 → 15 RPS sync in 30 s, hold 3 min | 0 5xx; overload only as `429` |
| `scenarios.js` `SCENARIO=soak` | 0.7 × peak for 2 h | as peak; error rate < 1 % (excl. 4xx); memory growth < 10 % (`sample_memory.sh`) |
| `sse.js` | 500 concurrent streams | stream TTFB p95 < 300 ms; > 99 % of streams end with a terminal event |

The fixture is the golden set's 3-page PDF (`eval/golden/synthetic-v1/eur-3page-pdf.pdf`).
Override it with `-e FIXTURE=…`.

## Real model vs stub

Full-volume runs use the **Gemini stub** (`DOCINTEL_GEMINI_STUB=true`; see
`src/docintel/extraction/stub.py`). Every part of the request path is real (upload, S3, SQS,
Postgres, validation, SSE) except the model call itself. The stub sleeps for a log-normal latency
(median 1.5 s, p95 about 2.7 s) and returns schema-valid JSON. This is what the §7.5 note asks
for: provider cost and quotas make full-volume real-model tests impractical, and they would mostly
measure the provider.

So read two numbers separately:

- **`sync_overhead`** (`timings_ms.total_ms − timings_ms.gemini_ms` from each response) is what
  this service adds. It is independent of the model and is the number to optimise.
- **`sync_latency`** is end to end. With the stub it shows whether the service fits the 4 s budget
  given a model that answers within 2.7 s at p95. With the real model it is dominated by the
  provider; measure that at controlled volume with `scripts/eval_golden.py`, which reports
  p50/p95.

The stub is refused when `DOCINTEL_ENV=prod`.

## Running locally

```bash
# 1. Stack in stub mode, INFO logs (DEBUG logging is a measurable cost at load)
DOCINTEL_GEMINI_STUB=true DOCINTEL_LOG_LEVEL=INFO docker compose up -d --build

# 2. A scenario (results/<scenario>.json + a text summary)
docker run --rm --network project_one_default -v "$PWD:/w" -w /w/loadtest \
  -e BASE_URL=http://api:8000 -e SCENARIO=baseline grafana/k6:1.3.0 run --quiet scenarios.js

# 3. SSE
docker run --rm --network project_one_default -v "$PWD:/w" -w /w/loadtest \
  -e BASE_URL=http://api:8000 grafana/k6:1.3.0 run --quiet sse.js

# 4. Soak with memory sampling (two terminals)
docker run … -e SCENARIO=soak … scenarios.js
loadtest/sample_memory.sh 7200 30 loadtest/results/soak-memory.csv
```

The knobs are `SCALE` (multiplies every rate), `DURATION` (steady-state length) and
`SSE_STREAMS`.

On PowerShell, use `-v "${PWD}:/w"`.

## Against staging

Use the same scripts with `-e BASE_URL=https://<staging-alb>` and staging's ECS services in stub
mode. Set `DOCINTEL_GEMINI_STUB=true` in the task definition's environment for the test window,
then remove it. Staging is also where the spike scenario's "scale-out < 3 min" criterion can be
measured, by watching the ECS service's running task count. The local stack has no autoscaler.

`results/` is git-ignored. Record the numbers that matter in the engineering journal.
