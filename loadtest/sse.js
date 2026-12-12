// SSE scenario from implementation.md §7.5: 500 concurrent streams, TTFB p95 < 300 ms.
//
// setup() submits one async job per stream; then every VU opens GET /jobs/{id}/stream at once and
// holds it until the job's terminal event (the server closes the stream then). For the streams
// to be live rather than replays of finished jobs, the jobs must still be in flight: run the
// stack with a slow stub and a wide worker, e.g.
//   DOCINTEL_GEMINI_STUB=true DOCINTEL_GEMINI_STUB_LATENCY_MS=20000 \
//   DOCINTEL_WORKER_CONCURRENCY=256 docker compose up -d --force-recreate api worker
// TTFB is the time to the first byte of the stream (the server writes `retry: 3000`
// immediately, after only the job-visibility query).
//
//   docker run --rm --network project_one_default -v "$PWD:/w" -w /w/loadtest \
//     -e BASE_URL=http://api:8000 grafana/k6:1.3.0 run sse.js
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';
import { BASE_URL, CLIENT_ID, submitAsync } from './lib.js';

const STREAMS = Number(__ENV.SSE_STREAMS || '500');
const RAMP_S = Number(__ENV.RAMP_S || '10');
const ttfb = new Trend('sse_ttfb', true);
const streamOpen = new Trend('sse_stream_open', true);
const completedEvents = new Counter('sse_completed_events');

export const options = {
  setupTimeout: '10m',
  scenarios: {
    streams: {
      executor: 'per-vu-iterations',
      vus: STREAMS,
      iterations: 1,
      maxDuration: __ENV.MAX_DURATION || '10m',
    },
  },
  thresholds: {
    sse_ttfb: ['p(95)<300'],
    'checks{check:stream ended with a terminal event}': ['rate>0.99'],
  },
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'],
};

// Phase 1: submit every job first, one at a time, so the stream storm below measures streaming,
// not 500 simultaneous uploads (run 1 did that: one API process spent 18 s p95 accepting
// uploads, and stream TTFB inherited it).
export function setup() {
  const jobs = [];
  for (let i = 0; i < STREAMS; i++) {
    const job = submitAsync();
    if (job) jobs.push(job);
  }
  if (jobs.length < STREAMS) throw new Error(`only ${jobs.length}/${STREAMS} jobs accepted`);
  return { jobs };
}

// Phase 2: streams open evenly over RAMP_S seconds (default 10 s = 50 opens/s, ~7x the peak
// submission rate) and are all held at once: the stub keeps jobs in flight for 20 s+, longer
// than the ramp, so all 500 overlap (sse_stream_open min > RAMP_S proves it). RAMP_S=0 is the
// thundering-herd stress case: 500 opens in the same instant (a capacity number, not the gate).
export default function (data) {
  const job = data.jobs[__VU - 1];
  sleep(((__VU - 1) * RAMP_S) / STREAMS);
  const res = http.get(`${BASE_URL}${job.stream_url}`, {
    headers: { 'X-Client-Id': CLIENT_ID, Accept: 'text/event-stream' },
    tags: { name: 'job_stream' },
    timeout: '600s',
  });
  // timings.waiting = time from request sent to first response byte.
  if (res.status === 200) {
    ttfb.add(res.timings.waiting);
    streamOpen.add(res.timings.duration);
  }
  const terminal = res.status === 200 && /event: (completed|failed)/.test(res.body || '');
  if (terminal) completedEvents.add(1);
  check(res, {
    'stream status 200': (r) => r.status === 200,
    'stream ended with a terminal event': () => terminal,
  });
}

export function handleSummary(data) {
  const m = data.metrics;
  const t = (name) =>
    m[name]
      ? `${name.padEnd(18)} p50=${Math.round(m[name].values.med)}ms p95=${Math.round(
          m[name].values['p(95)'],
        )}ms p99=${Math.round(m[name].values['p(99)'])}ms max=${Math.round(
          m[name].values.max,
        )}ms n=${m[name].values.count}`
      : `${name.padEnd(18)} (no samples)`;
  const lines = [
    `\nSSE streams=${STREAMS} ramp=${RAMP_S}s base=${BASE_URL}`,
    t('sse_ttfb'),
    t('sse_stream_open'),
    t('async_accept_latency'),
    `terminal events    ${m.sse_completed_events ? m.sse_completed_events.values.count : 0}/${STREAMS}`,
    `5xx                ${m.server_errors_5xx ? m.server_errors_5xx.values.count : 0}`,
    'thresholds:',
    ...Object.entries(m)
      .filter(([, v]) => v.thresholds)
      .flatMap(([k, v]) =>
        Object.entries(v.thresholds).map(([th, r]) => `  ${r.ok ? 'PASS' : 'FAIL'}  ${k}: ${th}`),
      ),
    '',
  ];
  return {
    [`${__ENV.SUMMARY_DIR || 'results'}/sse.json`]: JSON.stringify(data, null, 2),
    stdout: lines.join('\n'),
  };
}
