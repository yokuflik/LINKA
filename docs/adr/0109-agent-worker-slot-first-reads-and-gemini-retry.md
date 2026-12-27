# 0109: Agent worker reads only with a free slot; Gemini 429/503 retry; cached-token logging

Status: Accepted

## Context

1. **Double processing.** ADR 0094's pump read `agent_invoke_stream` without
   bound and only then waited on the semaphore inside each task. An entry
   waiting (or running) longer than `AGENT_INVOKE_STREAM_CLAIM_IDLE_MS` (60s)
   was reclaimed by the *same* worker's XAUTOCLAIM and dispatched again. A
   queued entry could run twice (duplicate reply); a turn running 60-90s was
   reclaimed mid-flight, hit its own turn lock and marked itself superseded.
2. **No retry on Gemini 429.** `gemini_client` raised on the first 429, ending
   the turn. The existing in-turn backoff (ADR 0079) covers only our own
   per-agent call budget, never a 429 from Google.
3. **Implicit caching is invisible.** `cachedContentTokenCount` was dropped.

## Decision

- **Slot first:** the pump acquires semaphore slots *before* `xreadgroup` and
  reads at most that many entries. Excess entries stay unread in Redis, where
  another replica can take them. Each task releases its slot when it ends.
- **Never re-dispatch our own work:** reclaimed entry ids already in flight in
  this process are skipped.
- **`AGENT_INVOKE_STREAM_CLAIM_IDLE_MS` 60s -> 120s**, above the turn timeout
  plus lock margin (90 + 20), so another replica cannot reclaim a live turn.
- **Retry in `gemini_client`** (`generate_turn` and `generate_structured`) on
  429 and 503 only: exponential backoff with jitter, honouring Google's
  `RetryInfo.retryDelay`. Bounded by `AGENT_GEMINI_HTTP_MAX_RETRIES` (3) and
  `AGENT_GEMINI_HTTP_RETRY_MAX_WAIT_SECONDS` (20) in total; a requested delay
  that does not fit fails immediately.
- **Observability:** `TurnUsage.cached_tokens`, plus one INFO line per turn call
  with the resolved `modelVersion`, prompt tokens and cached tokens.

## Consequences

- An entry orphaned by a crashed worker, or deferred by `_TurnBusy`, is
  retried after 120s instead of 60s.
- A turn waiting on a Gemini retry keeps its worker slot, and its waiting time
  counts toward the turn timeout and daily active-time budget. HTTP retries do
  not consume the per-agent calls/minute budget.
- Delivery is still at-least-once: a crash between sending and XACK can still
  repeat a turn.

## Rejected

- Raising the idle time alone: queue waiting time has no upper bound.
- Retrying timeouts and 4xx: a timeout has already spent most of the turn, and
  a bad request fails every time.
