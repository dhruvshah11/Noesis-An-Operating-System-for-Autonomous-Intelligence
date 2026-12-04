"""OpenRouter — unified API for 200+ open/closed models.

OpenRouter exposes an OpenAI-compatible wire format, so we extend
:class:`OpenAIProvider` and only swap headers/base-url.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from noesis.llm.base import DEFAULT_MAX_TOKENS, DEFAULT_TEMPERATURE, DEFAULT_TIMEOUT_S
from noesis.llm.openai_provider import OpenAIProvider
from noesis.types import ProviderType

if TYPE_CHECKING:
    from noesis.types import ChatMessage, ProviderResponse


class OpenRouterProvider(OpenAIProvider):
    provider_id = "openrouter"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        app_name: str = "Noesis",
        site_url: str = "https://github.com/noesis/noesis",
        model: str,
        temperature: float = DEFAULT_TEMPERATURE,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout: float = DEFAULT_TIMEOUT_S,
        **kwargs: object,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            org_id=None,  # OpenAI organisation header has no OpenRouter equivalent.
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            **kwargs,
        )
        self._app_name = app_name
        self._site_url = site_url

    # Override headers to include OpenRouter's recommended HTTP headers for
    # rankings / credits.
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": self._site_url,
            "X-Title": self._app_name,
        }

    # Override provider attribution so ProviderResponse reads as OpenRouter.
    async def _chat_impl(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict] | None,
        tool_choice: str | dict | None,
        **override_kwargs: object,
    ) -> ProviderResponse:
        resp = await super()._chat_impl(messages, tools=tools, tool_choice=tool_choice, **override_kwargs)
        resp.provider = ProviderType.OPENROUTER
        return resp
