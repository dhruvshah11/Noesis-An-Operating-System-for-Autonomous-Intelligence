"""Decide at startup (and on demand) whether agents get a language model.

``LLM_MODE``:
  * ``off``  — never register a model; agents use deterministic heuristics.
  * ``auto`` — register the model only if it answers a cheap probe
    (Ollama: the server is up *and* the model is pulled; hosted providers:
    credentials are present).  This is the default.
  * ``on``   — always register; failures surface as step errors.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from noesis.logging import get_logger

if TYPE_CHECKING:
    from noesis.config import Settings
    from noesis.kernel.kernel import Kernel

log = get_logger(__name__)


async def _probe_ollama(base_url: str, model: str) -> tuple[bool, str, list[str]]:
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/api/tags")
            resp.raise_for_status()
            models = [m.get("name", "") for m in resp.json().get("models", [])]
    except Exception as exc:
        return False, f"Ollama not reachable at {base_url} ({type(exc).__name__}). Start it with `ollama serve`.", []
    wanted = model if ":" in model else f"{model}:latest"
    if model in models or wanted in models:
        return True, f"Ollama is serving {model}.", models
    return False, f"Ollama is up but model '{model}' is not pulled. Run `ollama pull {model}`.", models


async def _configure_embeddings(kernel: Kernel, settings: Settings, available: list[str]) -> dict[str, Any]:
    """Register an embedding model when one is usable; retrieval works without it (BM25)."""
    info: dict[str, Any] = {"provider": settings.embedding_provider, "model": settings.embedding_model, "enabled": False, "reason": ""}
    if settings.llm_mode == "off":
        kernel._embedding_port = None
        info["reason"] = "LLM_MODE=off — retrieval uses BM25 keyword search only."
        return info
    if settings.embedding_provider == "ollama":
        if not available:
            _ok, _reason, available = await _probe_ollama(str(settings.ollama_base_url), settings.embedding_model)
        wanted = settings.embedding_model if ":" in settings.embedding_model else f"{settings.embedding_model}:latest"
        if settings.embedding_model not in available and wanted not in available:
            kernel._embedding_port = None
            info["reason"] = f"Embedding model '{settings.embedding_model}' not pulled (`ollama pull {settings.embedding_model}`); using BM25 only."
            return info
    try:
        from noesis.llm import get_embedding_provider

        kernel.register_embedding_port(get_embedding_provider())  # type: ignore[arg-type]
    except Exception as exc:
        kernel._embedding_port = None
        info["reason"] = f"Embedding provider unavailable: {exc}"[:300]
        return info
    info["enabled"] = True
    info["reason"] = f"Hybrid retrieval with {settings.embedding_provider}:{settings.embedding_model}."
    return info


def _register_profile(kernel: Kernel, settings: Settings) -> None:
    """Make the configured model visible to the router (and to cost accounting)."""
    from noesis.kernel.model_router import ModelClass, ModelProfile
    from noesis.types import ProviderType

    local = settings.default_provider in {"ollama", "llamacpp"}
    existing = [p for p in kernel._router._profiles if p.model_id == settings.default_model]
    if existing:
        return
    kernel.register_model_profile(
        ModelProfile(
            provider=ProviderType(settings.default_provider),
            model_id=settings.default_model,
            model_class=ModelClass.CHAT_FAST if local else ModelClass.CHAT_BALANCED,
            quality=0.7,
            code=0.75,
            context_tokens=32_000 if local else 128_000,
            max_output_tokens=settings.max_tokens,
            input_cost_per_1k=0.0,
            output_cost_per_1k=0.0,
            requires_gpu=local,
            tags=("configured", "local") if local else ("configured",),
        )
    )


async def configure_llm(kernel: Kernel, settings: Settings) -> dict[str, Any]:
    """Probe the configured provider and (de)register it on the kernel."""
    status = await _configure_chat(kernel, settings)
    status["embeddings"] = await _configure_embeddings(kernel, settings, list(status.get("available_models") or []))
    kb = kernel._services.get("knowledge")
    if kb is not None:
        kb.set_embedder(kernel._embedding_port)
    return status


async def _configure_chat(kernel: Kernel, settings: Settings) -> dict[str, Any]:
    status: dict[str, Any] = {
        "mode": settings.llm_mode,
        "provider": settings.default_provider,
        "model": settings.default_model,
        "enabled": False,
        "reason": "",
        "available_models": [],
        "checked_at": datetime.now(UTC).isoformat(),
    }
    if settings.llm_mode == "off":
        kernel._chat_port = None
        status["reason"] = "LLM_MODE=off — agents run deterministic heuristics."
        return status
    ok = True
    if settings.default_provider == "ollama":
        ok, reason, models = await _probe_ollama(str(settings.ollama_base_url), settings.default_model)
        status["reason"] = reason
        status["available_models"] = models
    if not ok and settings.llm_mode == "auto":
        kernel._chat_port = None
        log.warning("llm.disabled", reason=status["reason"])
        return status
    try:
        from noesis.llm import get_provider

        port = get_provider()
    except Exception as exc:
        kernel._chat_port = None
        status["reason"] = f"Provider '{settings.default_provider}' unavailable: {exc}"[:400]
        log.warning("llm.provider_build_failed", error=status["reason"])
        return status
    # Providers are duck-typed ChatPorts (BaseProvider does not subclass the
    # port), so compare the previous port by identity as a plain object.
    old: object = kernel._chat_port
    kernel.register_chat_port(port)  # type: ignore[arg-type]
    if old is not None and old is not port and hasattr(old, "aclose"):
        try:
            await old.aclose()
        except Exception:  # pragma: no cover - best effort
            pass
    status["enabled"] = True
    _register_profile(kernel, settings)
    if not status["reason"]:
        status["reason"] = f"Using {settings.default_provider}:{settings.default_model}."
    log.info("llm.enabled", provider=settings.default_provider, model=settings.default_model)
    return status


__all__ = ["configure_llm"]
