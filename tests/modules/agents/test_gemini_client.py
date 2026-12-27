"""gemini_client HTTP behaviour: 429/503 retry and cached-token parsing (ADR 0109)."""
import json
import logging

import httpx
import pytest

from modules.agents import gemini_client
from modules.agents.gemini_client import GeminiChatError, generate_structured, generate_turn

pytestmark = pytest.mark.asyncio

_USAGE = {
    "promptTokenCount": 5000, "candidatesTokenCount": 20, "totalTokenCount": 5020,
    "cachedContentTokenCount": 4096,
}


def _ok(text="hi", usage=None):
    body = {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "modelVersion": "gemini-test-flash",
    }
    if usage is not None:
        body["usageMetadata"] = usage
    return httpx.Response(200, json=body)


def _error(status, retry_delay=None):
    details = []
    if retry_delay is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay})
    return httpx.Response(status, json={"error": {"code": status, "details": details}})


@pytest.fixture
def gemini(monkeypatch):
    """Scripted Gemini server: `gemini(resp, ...)` returns (requests, sleeps)."""
    monkeypatch.setattr("config.vector_settings.GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gemini_client.random, "uniform", lambda low, high: high)
    real_client = httpx.AsyncClient

    def _script(*responses):
        pending, requests, sleeps = list(responses), [], []

        def _handler(request):
            requests.append(request)
            result = pending.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        async def _sleep(seconds):
            sleeps.append(seconds)

        monkeypatch.setattr(
            gemini_client.httpx, "AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(_handler), **kw),
        )
        monkeypatch.setattr(gemini_client.asyncio, "sleep", _sleep)
        return requests, sleeps

    return _script


async def _turn():
    return await generate_turn(
        system_prompt="s", contents=[{"role": "user", "parts": [{"text": "q"}]}], tool_schemas=[]
    )


@pytest.mark.parametrize("status", [429, 503])
async def test_retries_with_doubling_backoff_then_succeeds(gemini, status):
    requests, sleeps = gemini(_error(status), _error(status), _ok())
    result = await _turn()
    assert gemini_client.extract_text(result.content) == "hi"
    assert sleeps == [1, 2]
    assert len({r.content for r in requests}) == 1  # same body every time


async def test_gives_up_after_max_retries(gemini):
    requests, sleeps = gemini(*[_error(429)] * 4)
    with pytest.raises(GeminiChatError, match="429"):
        await _turn()
    assert len(requests) == 4
    assert sleeps == [1, 2, 4]


async def test_waits_at_least_the_delay_google_asked_for(gemini):
    _, sleeps = gemini(_error(429, retry_delay="7.5s"), _ok())
    await _turn()
    assert sleeps == [8.5]


async def test_requested_delay_over_the_cap_fails_without_waiting(gemini):
    requests, sleeps = gemini(_error(429, retry_delay="45s"))
    with pytest.raises(GeminiChatError, match="429"):
        await _turn()
    assert len(requests) == 1 and sleeps == []


async def test_cap_applies_to_the_total_wait(gemini):
    requests, sleeps = gemini(_error(429, retry_delay="12s"), _error(429, retry_delay="12s"))
    with pytest.raises(GeminiChatError):
        await _turn()
    assert len(requests) == 2 and sleeps == [13]


@pytest.mark.parametrize("body", [b"<html>busy</html>", b"[]", b'{"error": {"details": [{}]}}'])
async def test_unparseable_error_body_falls_back_to_plain_backoff(gemini, body):
    _, sleeps = gemini(httpx.Response(429, content=body), _ok())
    await _turn()
    assert sleeps == [1]


@pytest.mark.parametrize("failure", [_error(400), _error(500), httpx.ReadTimeout("slow")])
async def test_other_failures_are_not_retried(gemini, failure):
    requests, sleeps = gemini(failure)
    with pytest.raises(GeminiChatError):
        await _turn()
    assert len(requests) == 1 and sleeps == []


async def test_structured_call_retries_too(gemini):
    _, sleeps = gemini(_error(429), _ok(text=json.dumps({"ok": True})))
    result = await generate_structured(
        model="m", system_prompt="s", user_text="q", response_schema={"type": "OBJECT"}
    )
    assert result == {"ok": True}
    assert sleeps == [1]


async def test_cached_tokens_are_parsed_and_logged(gemini, caplog):
    gemini(_ok(usage=_USAGE))
    with caplog.at_level(logging.INFO, logger=gemini_client.__name__):
        result = await _turn()
    assert (result.usage.prompt_tokens, result.usage.cached_tokens) == (5000, 4096)
    assert "model=gemini-test-flash prompt=5000 cached=4096" in caplog.text


async def test_cached_tokens_default_to_zero_when_absent(gemini):
    gemini(_ok(usage={k: v for k, v in _USAGE.items() if k != "cachedContentTokenCount"}))
    assert (await _turn()).usage.cached_tokens == 0


@pytest.mark.parametrize("call", ["turn", "structured"])
async def test_api_key_is_sent_in_header_and_never_leaks(gemini, caplog, call):
    requests, _ = gemini(_error(400))
    with caplog.at_level(logging.DEBUG), pytest.raises(GeminiChatError) as exc_info:
        if call == "turn":
            await _turn()
        else:
            await generate_structured(model="m", system_prompt="", user_text="q", response_schema={})
    assert requests[0].headers["x-goog-api-key"] == "test-key"
    assert "test-key" not in str(requests[0].url)
    assert "400" in caplog.text  # the failure itself is still logged
    assert "test-key" not in caplog.text + str(exc_info.value)
