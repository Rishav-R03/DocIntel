// Load-test scenarios from implementation.md §7.5. One script, selected by SCENARIO:
//
//   baseline  5 RPS sync, 3-page PDF, 10 min           p95 sync < 4 s, 0 % 5xx
//   peak      x1.5 (7.5 RPS), 70 % async / 30 % sync    p95 sync < 4 s, async completion p95 < 60 s
//   spike     0 -> 3x baseline (15 RPS sync) in 30 s     no 5xx; only controlled 429s
//   soak      0.7 x peak for 2 h                        as peak; memory growth < 10 % (sampled
//                                                        outside k6: loadtest/sample_memory.sh)
//
// SCALE multiplies every rate (the local single-container stack runs at SCALE<1; staging at 1).
// DURATION overrides the steady-state length (e.g. a 10-minute soak smoke run).
// Run (see loadtest/README.md):
//   docker run --rm --network project_one_default -v "$PWD:/w" -w /w/loadtest \
//     -e BASE_URL=http://api:8000 -e SCENARIO=baseline grafana/k6:1.3.0 run scenarios.js
import http from 'k6/http';
import exec from 'k6/execution';
import { BASE_URL, awaitJob, extractSync, submitAsync } from './lib.js';

const SCENARIO = __ENV.SCENARIO || 'baseline';
const SCALE = Number(__ENV.SCALE || '1');
const BASELINE_RPS = 5;
const PEAK_RPS = BASELINE_RPS * 1.5;

// Rates are expressed per 100 s so fractional RPS (e.g. 2.25) stay exact.
const per100s = (rps) => Math.max(1, Math.round(rps * SCALE * 100));
const vus = (rps, seconds) => Math.max(5, Math.ceil(rps * SCALE * seconds * 1.5));

function mixed(rps, duration) {
  return {
    sync: {
      executor: 'constant-arrival-rate',
      exec: 'sync',
      rate: per100s(rps * 0.3),
      timeUnit: '100s',
      duration,
      preAllocatedVUs: vus(rps * 0.3, 6),
      maxVUs: vus(rps * 0.3, 30),
    },
    async_submit: {
      executor: 'constant-arrival-rate',
      exec: 'asyncSubmit',
      rate: per100s(rps * 0.7),
      timeUnit: '100s',
      duration,
      preAllocatedVUs: vus(rps * 0.7, 2),
      maxVUs: vus(rps * 0.7, 10),
    },
    // A slow probe that follows individual jobs to completion: measures end-to-end async time
    // (an upper bound on queue age) without polling every job.
    async_probe: {
      executor: 'constant-arrival-rate',
      exec: 'asyncProbe',
      rate: 6,
      timeUnit: '1m',
      duration,
      preAllocatedVUs: 10,
      maxVUs: 40,
    },
  };
}

const SCENARIOS = {
  baseline: {
    scenarios: {
      sync: {
        executor: 'constant-arrival-rate',
        exec: 'sync',
        rate: per100s(BASELINE_RPS),
        timeUnit: '100s',
        duration: __ENV.DURATION || '10m',
        preAllocatedVUs: vus(BASELINE_RPS, 6),
        maxVUs: vus(BASELINE_RPS, 30),
      },
    },
    thresholds: {
      sync_latency: ['p(95)<4000'],
      sync_overhead: ['p(95)<1000'], // service share of the budget (model excluded)
      server_errors_5xx: ['count==0'],
      error_rate: ['rate<0.01'],
      throttled_429: ['count==0'], // baseline is well under capacity: any 429 is a finding
    },
  },
  peak: {
    scenarios: mixed(PEAK_RPS, __ENV.DURATION || '10m'),
    thresholds: {
      sync_latency: ['p(95)<4000'],
      sync_overhead: ['p(95)<1000'],
      async_completion: ['p(95)<60000'],
      server_errors_5xx: ['count==0'],
    },
  },
  spike: {
    scenarios: {
      sync: {
        executor: 'ramping-arrival-rate',
        exec: 'sync',
        startRate: 0,
        timeUnit: '100s',
        preAllocatedVUs: vus(BASELINE_RPS * 3, 6),
        maxVUs: vus(BASELINE_RPS * 3, 30),
        stages: [
          { target: per100s(BASELINE_RPS * 3), duration: '30s' },
          { target: per100s(BASELINE_RPS * 3), duration: __ENV.DURATION || '3m' },
          { target: 0, duration: '30s' },
        ],
      },
    },
    thresholds: {
      server_errors_5xx: ['count==0'], // overload must surface as 429, never 5xx
      unexpected_status: ['count==0'],
    },
  },
  soak: {
    scenarios: mixed(PEAK_RPS * 0.7, __ENV.DURATION || '2h'),
    thresholds: {
      sync_latency: ['p(95)<4000'],
      sync_overhead: ['p(95)<1000'],
      async_completion: ['p(95)<60000'],
      // Release gate: error rate < 1 % excluding 4xx, over the 2 h soak.
      error_rate: ['rate<0.01'],
    },
  },
};

if (!SCENARIOS[SCENARIO]) throw new Error(`unknown SCENARIO ${SCENARIO}`);
export const options = {
  ...SCENARIOS[SCENARIO],
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'],
};

export function setup() {
  const res = http.get(`${BASE_URL}/health/ready`);
  if (res.status !== 200) exec.test.abort(`stack not ready: ${res.status} ${res.body}`);
  return { version: res.json('version') };
}

export function sync() {
  extractSync();
}

export function asyncSubmit() {
  submitAsync();
}

export function asyncProbe() {
  const job = submitAsync();
  if (job) awaitJob(job);
}

export function handleSummary(data) {
  const out = __ENV.SUMMARY_DIR || 'results';
  return {
    [`${out}/${SCENARIO}.json`]: JSON.stringify(data, null, 2),
    stdout: textSummary(data),
  };
}

function textSummary(data) {
  const m = data.metrics;
  const trend = (name) =>
    m[name]
      ? `${name.padEnd(22)} p50=${fmt(m[name].values.med)} p95=${fmt(m[name].values['p(95)'])} ` +
        `p99=${fmt(m[name].values['p(99)'])} max=${fmt(m[name].values.max)} n=${m[name].values.count}`
      : `${name.padEnd(22)} (no samples)`;
  const count = (name) => `${name.padEnd(22)} ${m[name] ? m[name].values.count : 0}`;
  const thresholds = Object.entries(m)
    .filter(([, v]) => v.thresholds)
    .flatMap(([k, v]) =>
      Object.entries(v.thresholds).map(([t, r]) => `  ${r.ok ? 'PASS' : 'FAIL'}  ${k}: ${t}`),
    );
  return [
    `\nscenario=${SCENARIO} scale=${SCALE} base=${BASE_URL}`,
    trend('sync_latency'),
    trend('sync_overhead'),
    trend('async_accept_latency'),
    trend('async_completion'),
    count('throttled_429'),
    count('server_errors_5xx'),
    count('unexpected_status'),
    `error_rate             ${m.error_rate ? (m.error_rate.values.rate * 100).toFixed(2) : '0.00'} %`,
    `http_reqs              ${m.http_reqs.values.count} (${m.http_reqs.values.rate.toFixed(2)}/s)`,
    'thresholds:',
    ...thresholds,
    '',
  ].join('\n');
}

const fmt = (ms) => (ms === undefined ? 'n/a' : `${Math.round(ms)}ms`);
