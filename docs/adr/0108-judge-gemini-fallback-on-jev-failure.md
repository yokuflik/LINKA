# 0108: Gemini fallback classifier when the jev judge call fails

Status: Accepted

## Context

ADR 0053/0076: the Judge gate classifies every execution-mode inbound message
via TypeSafe `jev`. When that call fails (TypeSafeError, 429, malformed
response) the gate fails open - the message is approved unchecked, so a
malicious message (prompt injection, info extraction, code execution) passes
straight to the main tool-calling turn whenever jev is down.

## Decision

Insert one layer between jev failure and fail-open:

`jev -> (on failure) Gemini classifier -> (on failure) fail-open`.

- Only the **text** path (`judge.evaluate_message`) gets the fallback. The
  unseeable-media path (ADR 0088) is unchanged: jev failure still fails open.
- The fallback is one isolated, tool-free, history-free `generate_structured`
  call returning four booleans (`on_topic`, `prompt_injection`,
  `info_extraction`, `code_execution`). The question wording is reused
  verbatim from `_build_jev_questions` (single source of truth); the customer
  message goes in `user_text`, never into the system prompt.
- Model: `AGENT_JUDGE_FALLBACK_MODEL`, default empty -> resolves to
  `gemini_client.GEMINI_CHAT_MODEL` (the same flash model as the main turn),
  deliberately stronger than the lite redirect model since it only runs
  during a jev outage.
- Booleans map to scores 1.0/0.0 and flow through the existing thresholds,
  `is_malicious`, redirect generation and `escalate_chat` unchanged.
- Own rate bucket `agent_judge_fallback_calls` (`AGENT_JUDGE_FALLBACK_CALLS_PER_MINUTE`,
  default 30), never the main Gemini budget, so a long jev outage cannot
  starve real turns. Over budget -> fail-open.
- Both engines failing stays **fail-open** (confirmed with the owner: if
  Gemini is down the agent cannot answer customers anyway).
- Tokens: Gemini returns no usage via `generate_structured`, so the same
  char/4 estimate as jev is recorded into the ADR 0059 windows.
- Audit: new `agent_judge_log.engine` column (`jev` | `gemini_fallback` |
  `fail_open` | `none`), added by an `ALTER TABLE` in `init_db.py` (no
  migrations in this project).

## Rejected

- Fail-closed when both fail: would silence the agent for real customers.
- Circuit breaker on repeated jev failures: deferred, not needed yet.
