"""
Embeddings from a local Ollama server: no key, no quota, no network beyond localhost.

Why a second embedder exists. Gemini's free tier caps gemini-embedding-001 at ~30k tokens a
minute, and a 300k-token corpus against that cap takes an hour of drip-feeding and fails on
any slip. A chunking sweep (EAP-81) re-embeds the corpus many times. Local embeddings make
that a ten-minute job instead of a day's quota. nomic-embed-text is 768-dim, the same width
as gemini-embedding-001 at our configured dimensionality, so the vector column is unchanged.

Same `Embedder` protocol, same L2 normalisation (`_unit`, shared with Gemini), same retry and
breaker. What differs: Ollama has no task_type, so documents and queries embed identically.
nomic-embed-text wants a prefix for that instead ("search_document: " / "search_query: "),
which is what the two methods add. The two sets of vectors - Gemini's and Ollama's - are not
comparable: a corpus embedded with one must be queried with the same one, which is why the
provider is a process-wide setting and not a per-request choice.
"""

from __future__ import annotations

from functools import lru_cache

import httpx

from eap.core.config import get_settings
from eap.llm.base import LLMError
from eap.llm.gemini import _unit
from eap.llm.resilience import CircuitBreaker, CircuitOpenError, call_with_retry

DOC_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, httpx.TimeoutException | httpx.ConnectError):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (429, 500, 502, 503, 504)


@lru_cache
def _breaker() -> CircuitBreaker:
    s = get_settings()
    # Its own breaker: a stalled Ollama must not trip the Gemini breaker, and vice versa.
    return CircuitBreaker(
        failure_threshold=s.breaker_failure_threshold, cooldown_seconds=s.breaker_cooldown_seconds
    )


class OllamaEmbedder:
    def __init__(
        self, base_url: str, model: str, dimensions: int, timeout_seconds: int, batch_size: int
    ) -> None:
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)
        self._model = model
        self._dimensions = dimensions
        self._batch_size = batch_size

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            out.extend(await self._embed([DOC_PREFIX + t for t in batch]))
        return out

    async def embed_query(self, text: str) -> list[float]:
        return (await self._embed([QUERY_PREFIX + text]))[0]

    async def _embed(self, inputs: list[str]) -> list[list[float]]:
        if not inputs:
            return []
        s = get_settings()

        async def _call() -> dict:
            r = await self._client.post("/api/embed", json={"model": self._model, "input": inputs})
            r.raise_for_status()
            return r.json()

        try:
            data = await _breaker().call(
                lambda: call_with_retry(
                    _call,
                    attempts=s.llm_retry_attempts,
                    base_delay_s=s.llm_retry_base_delay_ms / 1000,
                    is_transient=_is_transient,
                )
            )
        except CircuitOpenError:
            raise
        except Exception as exc:
            raise LLMError("embedding call failed") from exc

        embeddings = data.get("embeddings") or []
        if len(embeddings) != len(inputs):
            raise LLMError("embedding count did not match input count")
        vectors = [_unit(list(e)) for e in embeddings]
        if any(len(v) != self._dimensions for v in vectors):
            raise LLMError("embedding dimension did not match configuration")
        return vectors


@lru_cache
def get_ollama_embedder() -> OllamaEmbedder:
    s = get_settings()
    return OllamaEmbedder(
        base_url=s.ollama_base_url,
        model=s.ollama_embedding_model,
        dimensions=s.embedding_dimensions,
        timeout_seconds=s.llm_timeout_seconds,
        batch_size=s.embedding_batch_size,
    )
