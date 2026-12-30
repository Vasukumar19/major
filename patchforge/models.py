"""Talk to language models, and keep going when free ones are busy.

Names are ``service:model``:
    ollama:qwen2.5-coder:14b
    openrouter:MODEL     needs OPENROUTER_API_KEY; free models end in ":free"
    gemini:MODEL         needs GOOGLE_API_KEY
    openai:MODEL         needs OPENAI_API_KEY; set OPENAI_BASE_URL for compatible servers

Answers are streamed. Services keep a silent connection open while a model is
stuck, so without streaming a call could hang forever.
"""
from __future__ import annotations

import contextlib
import http.client
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)

# Settings of OpenRouter. Some free models otherwise think until they reach the
# length limit and never answer; others do not allow switching it off.
_THINK_LITTLE = {"reasoning": {"effort": "low"}}
_THINK_NOT = {"reasoning": {"enabled": False}}


class ModelError(RuntimeError):
    """A model call failed and trying again will not help."""


class ModelBusy(ModelError):
    """A model call failed for now: rate limit, overload or a dropped connection."""


class ModelSlow(ModelBusy):
    """No usable answer arrived within the time or length limit."""


class DailyLimit(ModelBusy):
    """Refused for a daily limit. It can be another model's: Google passes on what a busy model cannot take."""


@dataclass(frozen=True)
class Answer:
    text: str
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cut_off: bool = False  # The length limit ended the answer early.


class Model(Protocol):
    def ask(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0, first: int = 0) -> Answer: ...


class HostedModel:
    """Any service with an OpenAI-compatible chat endpoint."""

    def __init__(self, name: str, model: str, base_url: str, key: str, start_s: float = 120, limit_s: float = 600,
                 options: dict | None = None):
        """The answer must begin within ``start_s`` and be complete within ``limit_s`` seconds.

        ``options`` are extra settings that only this service understands.
        """
        self.name = name
        self.model = model
        self.url = f"{base_url.rstrip('/')}/chat/completions"
        self.key = key
        self.options = options or {}
        self.must_think = False
        self.start_s = start_s
        self.limit_s = limit_s

    def ask(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0, first: int = 0) -> Answer:
        body = {
            "model": self.model,
            "messages": _messages(system, prompt),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
            **self.options,
        }
        text, usage, finish = [], {}, ""
        try:
            for part in _stream(self.name, self.url, body, {"Authorization": f"Bearer {self.key}"}, self.start_s, self.limit_s):
                usage = part.get("usage") or usage
                for choice in part.get("choices") or []:
                    text.append((choice.get("delta") or {}).get("content") or "")
                    finish = choice.get("finish_reason") or finish
        except ModelError as exc:
            if self.options == _THINK_NOT and "easoning" in str(exc):
                self.options, self.must_think = _THINK_LITTLE, True
                raise ModelSlow(str(exc)) from exc
            raise
        if not finish:  # Seen in 4 of 322 answers of a free Gemini model.
            raise ModelBusy(f"{self.name}: the answer broke off")
        answer = Answer(_without_thoughts("".join(text)), self.name, int(usage.get("prompt_tokens") or 0),
                        int(usage.get("completion_tokens") or 0), finish == "length")
        if not answer.text.strip():
            if not answer.cut_off:
                raise ModelSlow(f"{self.name}: empty answer")
            if self.options == _THINK_LITTLE and not self.must_think:
                self.options = _THINK_NOT
            raise ModelSlow(f"{self.name}: used all {max_tokens} tokens for thinking and gave no answer")
        return answer


class OllamaModel:
    """Ollama through its own API.

    Its OpenAI-compatible endpoint has no context-size setting: it uses a small
    default and silently drops the part of a long prompt that does not fit.
    """

    def __init__(self, name: str, model: str, num_ctx: int, host: str = "", limit_s: float = 1800):
        self.name = name
        self.model = model
        self.num_ctx = num_ctx
        host = host or os.getenv("PATCHFORGE_OLLAMA_URL") or os.getenv("OLLAMA_HOST") or "http://localhost:11434"
        self.url = (host if "://" in host else f"http://{host}").rstrip("/") + "/api/chat"
        self.limit_s = limit_s

    def ask(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0, first: int = 0) -> Answer:
        body = {
            "model": self.model,
            "messages": _messages(system, prompt),
            "stream": True,
            "options": {"num_ctx": self.num_ctx, "num_predict": max_tokens, "temperature": temperature},
        }
        text, last = [], {}
        for last in _stream(self.name, self.url, body, {}, self.limit_s, self.limit_s):
            text.append((last.get("message") or {}).get("content") or "")
        return Answer(_without_thoughts("".join(text)), self.name, int(last.get("prompt_eval_count") or 0),
                      int(last.get("eval_count") or 0), last.get("done_reason") == "length")


class ModelTeam:
    """One or more models that cover for each other. Several threads may use one team.

    Free services count refused calls against their daily limits too. So a model gets
    one question at a time, and after a failure it is left alone, longer every time.
    """

    _FIRST_REST_S = 30.0  # Doubles with every failure in a row.
    _LONGEST_REST_S = 3600.0  # Also the rest after a daily limit.
    _REST_PER_WASTED_S = 3.0  # At least, for every second of the failed call.
    _GIVE_UP_S = 1800.0  # Without any answer to a question.
    _POLL_S = 2.0

    def __init__(self, models: list[Model], sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.models = list(models)
        self.sleep = sleep
        self.clock = clock
        self._failures = dict.fromkeys(self.models, 0)  # In a row.
        self._at_limit = dict.fromkeys(self.models, False)  # Whether the last failure was a daily limit.
        self._free_at = dict.fromkeys(self.models, 0.0)  # Infinite while a model is answering.
        self._problem = ModelError("No model was available.")  # The last one, whichever question met it.
        self._lock = threading.Lock()  # To take, free or remove a model. Never held while one is asked.

    @property
    def at_once(self) -> int:
        """How many questions to ask at the same time: one per hosted model. A local model needs the whole computer."""
        return 1 if any(isinstance(m, OllamaModel) for m in self.models) else max(1, len(self.models))

    def ask(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0, first: int = 0) -> Answer:
        """``first`` picks who is asked first, so several patches come from several models."""
        slow: Counter[Model] = Counter()
        give_up, waiting = self.clock() + self._GIVE_UP_S, False
        while models := [m for m in self.models if slow[m] < 2]:  # Every slow answer uses up quota.
            model, wakes_at = self._take(models, first)
            if model is None:
                if wakes_at and all(self._at_limit[m] for m in self.models):
                    raise ModelError(f"Every model has reached its daily limit. {self._problem}") from self._problem
                if max(self.clock(), wakes_at) >= give_up:
                    break
                if wakes_at and not waiting:
                    logger.info("every model is busy; waiting")
                    waiting = True
                self.sleep(self._POLL_S)
                continue
            started, rest = self.clock(), 0.0
            try:
                answer = model.ask(prompt, system, max_tokens, temperature)
                self._failures[model], self._at_limit[model] = 0, False
                logger.info("%s answered in %.0f s (%d tokens)", answer.model, self.clock() - started, answer.output_tokens)
                return answer
            except ModelBusy as exc:
                slow[model] += isinstance(exc, ModelSlow)
                rest = self._rest(model, exc, self.clock() - started)
                logger.info("%s (not asked again for %.0f s)", exc, rest)
            except ModelError as exc:
                self._problem, rest = exc, math.inf
                with self._lock:
                    self.models = [m for m in self.models if m is not model]
                logger.warning("Not asking this model again: %s", exc)
            finally:
                with self._lock:
                    self._free_at[model] = self.clock() + rest
        raise ModelError(str(self._problem)) from self._problem

    def _take(self, models: list[Model], first: int) -> tuple[Model | None, float]:
        """Take a free model. If there is none, tell when the first one wakes up, or 0 while one of them is answering."""
        with self._lock:
            if free := [m for m in models if self._free_at[m] <= self.clock()]:
                model = free[first % len(free)]
                self._free_at[model] = math.inf
                return model, 0.0
            times = [self._free_at[m] for m in models]
            return None, 0.0 if math.inf in times else min(times)

    def _rest(self, model: Model, exc: ModelBusy, took: float) -> float:
        self._problem, self._at_limit[model] = exc, isinstance(exc, DailyLimit)
        rest = math.inf if self._at_limit[model] else self._FIRST_REST_S * 2 ** self._failures[model]
        self._failures[model] += 1
        return max(min(rest, self._LONGEST_REST_S), self._REST_PER_WASTED_S * took)


def default_limits(names: list[str]) -> tuple[int, int]:
    """(context, answer) sizes in tokens.

    A local model must fit in graphics memory. Hosted models have room to spare,
    and many spend part of the answer limit on hidden reasoning.
    """
    return (8192, 2048) if any(n.startswith("ollama:") for n in names) else (65536, 16384)


def build_models(names: list[str], num_ctx: int) -> ModelTeam:
    return ModelTeam([_build(name, num_ctx) for name in names])


def _build(name: str, num_ctx: int) -> Model:
    hosted = {
        "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
        "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GOOGLE_API_KEY"),
        "openai": (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1", "OPENAI_API_KEY"),
    }
    service, _, model = name.partition(":")
    if service == "ollama" and model:
        return OllamaModel(name, model, num_ctx)
    if service not in hosted or not model:
        raise ValueError(f"Unknown model name {name!r}. Use service:model, where the service is one of: {', '.join([*hosted, 'ollama'])}.")
    url, variable = hosted[service]
    key = os.getenv(variable, "")
    if not key and url.startswith("https://"):
        raise ValueError(f"{name} needs an API key: write {variable}=YOUR_KEY into the file .env (see README.md).")
    return HostedModel(name, model, url, key, options=_THINK_LITTLE if service == "openrouter" else None)


def _messages(system: str, prompt: str) -> list[dict]:
    # Old source files can hold undecodable bytes; services reject those.
    prompt = prompt.encode("utf-8", "replace").decode("utf-8")
    return [{"role": "system", "content": system}] * bool(system) + [{"role": "user", "content": prompt}]


def _without_thoughts(text: str) -> str:
    """Some open models put their thinking into the answer. Edits drafted there must not count."""
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # Joins characters that were sent in halves.
    return re.sub(r"\A\s*<(think|thinking|thought)>.*?(</\1>\s*|\Z)", "", text, flags=re.S)


def _stream(name: str, url: str, body: dict, headers: dict, start_s: float, limit_s: float) -> Iterator[dict]:
    """The JSON parts of a streamed answer, whether sent as events or as plain lines."""
    request = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
    started = time.monotonic()
    parts = 0
    try:
        with urllib.request.urlopen(request, timeout=start_s) as response:
            for line in response:
                if time.monotonic() - started > (limit_s if parts else start_s):
                    raise ModelSlow(f"{name}: {'no complete answer' if parts else 'no answer'} in time")
                line = line.strip().removeprefix(b"data:").strip()
                if not line.startswith(b"{"):  # Blank, "[DONE]" or a keep-alive comment.
                    continue
                part = json.loads(line)
                if part.get("error"):
                    raise _failure(name, part["error"])
                parts += 1
                yield part
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(OSError, http.client.HTTPException):  # Even an error message can break off.
            detail = exc.read().decode(errors="replace")
        raise _failure(name, detail, exc.code) from exc
    except TimeoutError as exc:
        raise ModelSlow(f"{name}: the connection went silent") from exc
    except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError):
            raise ModelSlow(f"{name}: no answer in time") from exc
        # A local service that is not running will not appear; a lost connection to the internet comes back.
        kind = ModelError if name.startswith("ollama:") and isinstance(reason, ConnectionRefusedError) else ModelBusy
        hint = ". Is Ollama running?" if kind is ModelError else ""
        raise kind(f"{name}: {type(reason).__name__}: {reason}{hint}") from exc
    if not parts:
        raise ModelBusy(f"{name}: empty answer")


def _failure(name: str, detail: object, status: int = 0) -> ModelError:
    """Sort an error into "try again later" and "will not work", with a short message."""
    text = detail if isinstance(detail, str) else json.dumps(detail)
    if isinstance(detail, str):
        with contextlib.suppress(ValueError):
            detail = json.loads(detail)
    if isinstance(detail, list) and detail:  # Gemini wraps its errors in a list.
        detail = detail[0]
    if isinstance(detail, dict):
        detail = detail.get("error", detail)
    reason = text
    if isinstance(detail, dict):
        code = detail.get("code")
        status = status or (code if isinstance(code, int) else 0)
        metadata = detail.get("metadata")
        raw = metadata.get("raw") if isinstance(metadata, dict) else None
        reason = str(raw or detail.get("message") or text)
    reason = re.sub(r"\A.*?(?=Quota exceeded)", "", reason, flags=re.S)  # Google starts with general advice.
    message = f"{name}: HTTP {status}: {' '.join(reason.split())[:200]}"
    daily = re.search(r"per[- ]?day|daily", text, re.I)
    temporary = status in (0, 408, 409, 425, 429) or status >= 500
    kind = ModelError if not temporary else DailyLimit if daily else ModelBusy
    return kind(message)
