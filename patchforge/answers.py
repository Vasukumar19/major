"""Keep every model answer on disk, so a continued run does not pay for the same question twice."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
from dataclasses import asdict
from pathlib import Path

from .models import Answer, Model


class SavedAnswers:
    """Answers a question from disk if this team of models was asked exactly the same before.

    A run that a daily limit stopped in the middle of a task then goes on where it
    was. It cannot get better answers by being repeated.
    """

    def __init__(self, model: Model, name: str, folder: str | Path):
        self.model = model
        self.name = name
        self.folder = Path(folder)

    @property
    def at_once(self) -> int:
        return getattr(self.model, "at_once", 1)

    def ask(self, prompt: str, system: str = "", max_tokens: int = 2048, temperature: float = 0.0, first: int = 0) -> Answer:
        question = json.dumps([self.name, system, prompt, max_tokens, temperature, first])
        path = self.folder / f"{hashlib.sha256(question.encode()).hexdigest()[:32]}.json"
        with contextlib.suppress(FileNotFoundError, ValueError):  # A crash of the computer can leave an empty file.
            return Answer(**json.loads(path.read_text("utf-8")))
        answer = self.model.ask(prompt, system, max_tokens, temperature, first)
        path.parent.mkdir(parents=True, exist_ok=True)
        unfinished = path.with_suffix(f".{threading.get_ident()}.tmp")
        unfinished.write_text(json.dumps(asdict(answer)), encoding="utf-8")
        os.replace(unfinished, path)  # Never leaves half an answer behind.
        return answer
