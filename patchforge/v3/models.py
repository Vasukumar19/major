"""Choose a model by name and make calls to it reliable.

Names are ``service:model``:
    ollama:qwen2.5-coder:14b
    openrouter:MODEL     needs OPENROUTER_API_KEY; free models end in ":free"
    gemini:MODEL         needs GOOGLE_API_KEY
    openai:MODEL         needs OPENAI_API_KEY; set OPENAI_BASE_URL for compatible servers
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Callable

from patchforge.models.provider import (
    GeminiProvider,
    Generation,
    ModelProvider,
    OpenAICompatibleProvider,
    OpenRouterProvider,
)


class ModelError(RuntimeError):
    """A model call failed for good."""


class OllamaChatProvider(ModelProvider):
    """Ollama through its own API.

    The older OllamaProvider uses the OpenAI-compatible endpoint, which has no
    context-size setting: Ollama ignores the ``num_ctx`` sent there, uses its
    default, and silently drops the part of a long prompt that does not fit.
    """

    def __init__(self, model: str, num_ctx: int, host: str = "", timeout_s: int = 600):
        self.model = model
        self.num_ctx = num_ctx
        host = host or os.getenv("PATCHFORGE_OLLAMA_URL") or os.getenv("OLLAMA_HOST") or "http://localhost:11434"
        self.host = (host if "://" in host else f"http://{host}").rstrip("/")
        self.timeout_s = timeout_s

    def generate_one(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0) -> Generation:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "stream": False,
            "options": {"num_ctx": self.num_ctx, "num_predict": max_tokens, "temperature": temperature},
        }
        request = urllib.request.Request(
            f"{self.host}/api/chat", json.dumps(payload).encode(), {"Content-Type": "application/json"}
        )
        started = time.time()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            raise ModelError(f"Ollama HTTP {exc.code}: {exc.read().decode(errors='replace')[:300]}") from exc
        return Generation(
            text=data.get("message", {}).get("content", ""),
            model=self.model,
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            latency_s=time.time() - started,
        )


class RetryingProvider(ModelProvider):
    """Waits and retries when a service is busy, for example a free tier's rate limit."""

    def __init__(self, inner: ModelProvider, waits: tuple[float, ...] = (5, 15, 30, 60), sleep: Callable[[float], None] = time.sleep):
        self.inner = inner
        self.waits = waits
        self.sleep = sleep

    def generate_one(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0) -> Generation:
        # Prompts can carry undecodable bytes from old source files; services reject those.
        prompt = prompt.encode("utf-8", "replace").decode("utf-8")
        for wait in (*self.waits, None):
            try:
                return self.inner.generate_one(prompt, system=system, max_tokens=max_tokens, temperature=temperature)
            except Exception as exc:  # Providers raise many types; only the message tells them apart.
                if wait is None or not _is_temporary(exc):
                    raise ModelError(f"{type(exc).__name__}: {exc}") from exc
                self.sleep(wait)
        raise AssertionError("unreachable")


def _is_temporary(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
        return True
    return bool(re.search(r"HTTP (408|429|5\d\d)\b", str(exc)))


def default_limits(name: str) -> tuple[int, int]:
    """(context, answer) sizes in tokens.

    A local model must fit in graphics memory. Hosted models have room to spare,
    and many spend part of the answer limit on hidden reasoning.
    """
    return (8192, 2048) if name.startswith("ollama:") else (32768, 8192)


def build_provider(name: str, num_ctx: int) -> ModelProvider:
    service, _, model = name.partition(":")
    if service == "ollama" and model:
        return RetryingProvider(OllamaChatProvider(model, num_ctx))
    hosted = {"openrouter": OpenRouterProvider, "gemini": GeminiProvider, "openai": OpenAICompatibleProvider}
    if service in hosted and model:
        return RetryingProvider(hosted[service](model=model))
    raise ValueError(f"Unknown model name {name!r}. Use service:model, for example ollama:qwen2.5-coder:14b.")
