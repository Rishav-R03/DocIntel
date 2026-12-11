# Model cost spike

**Fired by:** `docintel-<env>-daily-model-spend` (model spend over the daily threshold, from the
`CostUSD` EMF metric).

## What the system already does

Every Gemini attempt (including failed ones and fallbacks) emits `CostUSD`, token counts and an
`llm_call_audit` row priced from an **effective-dated** price table. It does **not** stop spending
on its own: there is no hard budget cut-off (an outage of our own making is worse than a bill).
Per-client quotas arrive with API Gateway usage plans (Phase 7).

## Find the cause (dashboard `docintel-<env>-cost` first)

| Signal | Likely cause |
|---|---|
| `ModelCalls` up, `Outcome=success` dominant, per-call cost flat | **Volume.** Legitimate growth, or one client looping. |
| `Outcome` errors up, calls per job > 1 | **Retries**: provider trouble (see [gemini-outage.md](gemini-outage.md)) or a request type that always fails and is retried. |
| Per-call cost up, call count flat | **Price or tokens**: a price change took effect (check the price table dates), bigger documents, or a schema/prompt change that raised output or thinking tokens. |
| `unknown_model_price` errors in logs | A model with no price entry: cost is recorded as null, so spend is **under**-reported. Add the price. |

Who is spending (Postgres, the source of truth for cost):

```sql
SELECT j.client_id, a.model, a.outcome, count(*) AS calls, sum(a.estimated_cost_usd) AS usd,
       sum(coalesce(a.output_tokens, 0) + coalesce(a.thinking_tokens, 0)) AS out_tokens
FROM llm_call_audit a JOIN jobs j ON j.id = a.job_id
WHERE a.created_at > now() - interval '24 hours'
GROUP BY 1, 2, 3 ORDER BY usd DESC NULLS LAST LIMIT 20;
```

## Act

| Cause | Action |
|---|---|
| One client looping | Contact them; block the client at the gateway/WAF if it continues. Idempotency keys stop duplicate *async* jobs, not new submissions. |
| Retry storm | Fix per [gemini-outage.md](gemini-outage.md); lower `DOCINTEL_RETRY_MAX_ATTEMPTS_ASYNC` temporarily. |
| Price change | Expected? Update the forecast and the alarm threshold (`daily_cost_alarm_usd`). Consider moving schemas to the cheaper model. |
| Token growth | Compare `OutputTokens`/`ThinkingTokens` per call before vs after the last deploy; roll back a prompt/schema change if it caused it. |

## Verify

- Hourly spend on the dashboard returns to baseline; the alarm clears at the next daily evaluation.
- Write down the cause and, if the threshold was wrong, change it in Terraform rather than ignoring the alarm.
