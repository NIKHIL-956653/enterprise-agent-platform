"""
The Ollama embedder against a scripted HTTP transport. No server, no model.

Two things matter here: that the provider switch picks it, and that it is interchangeable
with the Gemini one from the caller's side - same normalisation, same failure shapes.
"""

import math

import httpx
import pytest

from eap.core.config import get_settings
from eap.llm import ollama
from eap.llm.base import LLMError
from eap.llm.ollama import DOC_PREFIX, QUERY_PREFIX, OllamaEmbedder


def make(handler, dims: int = 3, batch: int = 2) -> OllamaEmbedder:
    e = OllamaEmbedder("http://ollama.test", "nomic", dims, 5, batch)
    e._client = httpx.AsyncClient(base_url="http://ollama.test", transport=httpx.MockTransport(handler))
    return e


def echo(request: httpx.Request) -> httpx.Response:
    """One vector per input: [1, 0, 0] scaled by the input's position, so order is visible."""
    body = request.read()
    import json

    inputs = json.loads(body)["input"]
    echo.seen.append(inputs)
    return httpx.Response(200, json={"embeddings": [[float(i + 1), 0.0, 0.0] for i in range(len(inputs))]})


@pytest.fixture(autouse=True)
def _reset():
    echo.seen = []
    ollama._breaker.cache_clear()
    yield
    ollama._breaker.cache_clear()


async def test_documents_are_prefixed_batched_and_unit_length():
    e = make(echo)
    vecs = await e.embed_documents(["a", "b", "c"])
    assert len(vecs) == 3 and all(math.isclose(sum(v * v for v in x), 1.0) for x in vecs)
    assert echo.seen == [[DOC_PREFIX + "a", DOC_PREFIX + "b"], [DOC_PREFIX + "c"]]


async def test_query_uses_the_query_prefix():
    e = make(echo)
    await e.embed_query("why")
    assert echo.seen == [[QUERY_PREFIX + "why"]]


async def test_empty_input_makes_no_call():
    e = make(echo)
    assert await e.embed_documents([]) == []
    assert echo.seen == []


async def test_wrong_width_is_rejected():
    e = make(echo, dims=4)
    with pytest.raises(LLMError):
        await e.embed_documents(["a"])


async def test_short_response_is_rejected():
    def short(_r):
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0, 0.0]]})

    with pytest.raises(LLMError):
        await make(short).embed_documents(["a", "b"])


async def test_server_error_becomes_llm_error():
    def down(_r):
        return httpx.Response(503)

    with pytest.raises(LLMError):
        await make(down).embed_query("x")


def test_provider_switch_picks_ollama(monkeypatch: pytest.MonkeyPatch):
    from eap.llm import provider

    monkeypatch.setenv("EMBEDDING_PROVIDER", "ollama")
    get_settings.cache_clear()
    ollama.get_ollama_embedder.cache_clear()
    try:
        assert isinstance(provider.get_embedder(), OllamaEmbedder)
    finally:
        get_settings.cache_clear()
        ollama.get_ollama_embedder.cache_clear()
