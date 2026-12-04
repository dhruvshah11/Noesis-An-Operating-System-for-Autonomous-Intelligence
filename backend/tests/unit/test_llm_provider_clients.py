"""Every provider must build its HTTP client with only the runtime dependencies.

The production image installs no dev extras, so ``h2`` (needed by httpx for
``http2=True``) is absent there. A provider that asks for HTTP/2 raises
``ImportError`` on its first call, and every agent silently falls back to its
heuristics. This test blocks ``h2`` and builds each provider's client.
"""

from __future__ import annotations

import sys

import pytest

from noesis.llm.anthropic_provider import AnthropicProvider
from noesis.llm.gemini_provider import GeminiProvider
from noesis.llm.ollama_provider import OllamaEmbeddingProvider, OllamaProvider
from noesis.llm.openai_provider import OpenAIEmbeddingProvider, OpenAIProvider

PROVIDERS = [
    lambda: OllamaProvider(base_url="http://127.0.0.1:11434", model="m"),
    lambda: OllamaEmbeddingProvider(base_url="http://127.0.0.1:11434", model="e", dimensions=8),
    lambda: OpenAIProvider(api_key="k", model="m"),
    lambda: OpenAIEmbeddingProvider(api_key="k", model="e", dimensions=8),
    lambda: AnthropicProvider(api_key="k", model="m"),
    lambda: GeminiProvider(api_key="k", model="m"),
]


@pytest.mark.parametrize("make", PROVIDERS)
async def test_client_builds_without_h2(make, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "h2", None)  # import h2 -> ImportError
    provider = make()
    client = provider._get_client()
    try:
        assert not client.is_closed
    finally:
        await client.aclose()
