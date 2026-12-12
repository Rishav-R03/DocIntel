// Shared helpers for the k6 scenarios (implementation.md §7.5).
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

export const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';
export const CLIENT_ID = __ENV.CLIENT_ID || 'k6-loadtest';
// The release-gate document: a 3-page PDF (eval/golden/synthetic-v1/eur-3page-pdf.pdf).
const FIXTURE = open(__ENV.FIXTURE || '../eval/golden/synthetic-v1/eur-3page-pdf.pdf', 'b');

export const syncLatency = new Trend('sync_latency', true);
export const syncOverhead = new Trend('sync_overhead', true);
export const asyncAcceptLatency = new Trend('async_accept_latency', true);
export const asyncCompletion = new Trend('async_completion', true);
export const throttled = new Counter('throttled_429');
export const serverErrors = new Counter('server_errors_5xx');
export const unexpected = new Counter('unexpected_status');
// Release-gate error rate: 5xx and transport failures over all extraction requests (4xx excluded).
export const errorRate = new Rate('error_rate');

const HEADERS = { 'X-Client-Id': CLIENT_ID };

function body() {
  return {
    file: http.file(FIXTURE, 'invoice.pdf', 'application/pdf'),
    schema_id: 'invoice.v1',
  };
}

function tally(res, okStatus) {
  errorRate.add(res.status === 0 || res.status >= 500);
  if (res.status === 429) throttled.add(1);
  else if (res.status >= 500) serverErrors.add(1);
  else if (res.status !== okStatus) unexpected.add(1);
}

export function extractSync() {
  const res = http.post(`${BASE_URL}/api/v1/extract?mode=sync`, body(), {
    headers: HEADERS,
    tags: { name: 'extract_sync' },
    timeout: '60s',
  });
  tally(res, 200);
  // Latency is recorded for successful extractions only; 429s are counted separately (a fast
  // rejection would otherwise flatter the percentile).
  if (res.status === 200) {
    syncLatency.add(res.timings.duration);
    // What the service adds on top of the model call (upload, staging, DB, validation): the
    // part this system controls, independent of whether the model is real or the stub.
    const t = res.json('timings_ms');
    if (t) syncOverhead.add(t.total_ms - t.gemini_ms);
  }
  check(res, { 'sync: 200 or controlled 429': (r) => r.status === 200 || r.status === 429 });
  return res;
}

export function submitAsync() {
  const res = http.post(`${BASE_URL}/api/v1/extract?mode=async`, body(), {
    headers: HEADERS,
    tags: { name: 'extract_async' },
  });
  tally(res, 202);
  if (res.status === 202) asyncAcceptLatency.add(res.timings.duration);
  check(res, { 'async: 202': (r) => r.status === 202 });
  return res.status === 202 ? res.json() : null;
}

// Polls a job to a terminal state; the elapsed time bounds queue age + processing from above.
export function awaitJob(job, maxSeconds = 180) {
  const started = Date.now();
  while ((Date.now() - started) / 1000 < maxSeconds) {
    const res = http.get(`${BASE_URL}${job.status_url}`, {
      headers: HEADERS,
      tags: { name: 'job_status' },
    });
    if (res.status === 200) {
      const status = res.json('status');
      if (status === 'COMPLETED' || status === 'FAILED') {
        asyncCompletion.add(Date.now() - started);
        check(status, { 'async job completed': (s) => s === 'COMPLETED' });
        return status;
      }
    }
    sleep(2);
  }
  check(null, { 'async job completed': () => false });
  return null;
}
