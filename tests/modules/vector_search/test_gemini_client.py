"""HTTP-shape coverage for the raw-httpx Gemini embedding client (ADR 0042):
successful batch/query embed, a length-mismatch response, a 429 on the query
path, and the missing-API-key guard. httpx itself is mocked via monkeypatch
on httpx.AsyncClient.post (no real network call, no live Gemini dependency).
"""
import httpx
import pytest

import config.vector_settings as vector_settings
from modules.vector_search import gemini_client
from modules.vector_search.errors import (
    EmbeddingProviderError,
    EmbeddingProviderQuotaExceededError,
    EmbeddingProviderUnavailableError,
)

pytestmark = pytest.mark.asyncio


class _FakeResponse:
    def __init__(self, status_code=200, json_body=None):
        self.status_code = status_code
        self._json = json_body or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)

    def json(self):
        return self._json


def _patch_post(monkeypatch, response: _FakeResponse):
    async def _fake_post(self, url, headers=None, json=None):
        return response

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setattr(vector_settings, "GEMINI_API_KEY", "test-key")
    yield


async def test_embed_batch_returns_vectors_in_order(monkeypatch):
    _patch_post(
        monkeypatch,
        _FakeResponse(200, {"embeddings": [{"values": [0.1, 0.2]}, {"values": [0.3, 0.4]}]}),
    )
    result = await gemini_client.embed_batch(["a", "b"])
    assert result == [[0.1, 0.2], [0.3, 0.4]]


async def test_embed_batch_length_mismatch_raises(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(200, {"embeddings": [{"values": [0.1, 0.2]}]}))
    with pytest.raises(EmbeddingProviderError):
        await gemini_client.embed_batch(["a", "b"])


async def test_embed_batch_http_error_raises_provider_error(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(500, {}))
    with pytest.raises(EmbeddingProviderError):
        await gemini_client.embed_batch(["a"])


async def test_embed_query_returns_vector(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(200, {"embedding": {"values": [0.5, 0.6]}}))
    result = await gemini_client.embed_query("hi")
    assert result == [0.5, 0.6]


async def test_embed_query_429_raises_quota_exceeded(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(429, {}))
    with pytest.raises(EmbeddingProviderQuotaExceededError):
        await gemini_client.embed_query("hi")


async def test_missing_api_key_raises_unavailable(monkeypatch):
    monkeypatch.setattr(vector_settings, "GEMINI_API_KEY", "")
    with pytest.raises(EmbeddingProviderUnavailableError):
        await gemini_client.embed_query("hi")
    with pytest.raises(EmbeddingProviderUnavailableError):
        await gemini_client.embed_batch(["hi"])


async def test_embed_query_malformed_response_raises_provider_error(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(200, {"unexpected": "shape"}))
    with pytest.raises(EmbeddingProviderError):
        await gemini_client.embed_query("hi")


def _capture_post(monkeypatch, response):
    seen = {}

    async def _fake_post(self, url, headers=None, json=None):
        seen["body"] = json
        return response

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
    return seen


async def test_embed_batch_sends_task_type_per_request(monkeypatch):
    seen = _capture_post(monkeypatch, _FakeResponse(200, {"embeddings": [{"values": [0.1]}, {"values": [0.2]}]}))
    await gemini_client.embed_batch(["a", "b"])
    assert [r["taskType"] for r in seen["body"]["requests"]] == ["RETRIEVAL_DOCUMENT"] * 2


async def test_embed_query_sends_retrieval_query_task_type(monkeypatch):
    seen = _capture_post(monkeypatch, _FakeResponse(200, {"embedding": {"values": [0.1]}}))
    await gemini_client.embed_query("hi")
    assert seen["body"]["taskType"] == "RETRIEVAL_QUERY"


async def test_embed_batch_429_raises_quota_exceeded(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(429))
    with pytest.raises(EmbeddingProviderQuotaExceededError):
        await gemini_client.embed_batch(["a"])


async def test_embed_batch_4xx_exposes_status_class(monkeypatch):
    _patch_post(monkeypatch, _FakeResponse(400))
    with pytest.raises(EmbeddingProviderError) as ei:
        await gemini_client.embed_batch(["a"])
    assert ei.value.is_client_error


@pytest.mark.parametrize("call", ["batch", "query"])
async def test_api_key_is_sent_in_header_and_never_leaks(monkeypatch, caplog, call):
    requests = []

    def _handler(request):
        requests.append(request)
        return httpx.Response(400, json={})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        gemini_client.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(_handler), **kw),
    )
    with caplog.at_level("DEBUG"), pytest.raises(EmbeddingProviderError) as exc_info:
        await (gemini_client.embed_batch(["a"]) if call == "batch" else gemini_client.embed_query("a"))
    assert requests[0].headers["x-goog-api-key"] == "test-key"
    assert "test-key" not in str(requests[0].url)
    assert "400" in caplog.text  # the failure itself is still logged
    assert "test-key" not in caplog.text + str(exc_info.value)
