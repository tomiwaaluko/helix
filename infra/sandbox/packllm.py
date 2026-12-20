"""The scripted stand-in for a model, and the cache probes used by generation and replay.

Needs the worker package on PYTHONPATH (`helix`), nothing else. There is no provider, no key
and no network here: `ScriptedModel` answers from the fictional world, `CacheMiss` is what a
replay must hit if an entry is missing, and `CountingCache` proves hits and misses exactly.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from helix.tools.llm_cache import LLMCache
from packworld import Question, World

_DOC_MARK = re.compile(r"\[doc_id=(doc-\d{4})\]")
_QUESTION_LINE = re.compile(r"^Question: (.*?)\n\nEvidence:\n", re.DOTALL)
IDK = "I don't know"


class CacheMiss(RuntimeError):
    """Raised by the replay's model functions: a replay must never reach the model."""


def words(text: str) -> int:
    return len(text.split())


def messages_digest(messages: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps(messages, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass
class ScriptedModel:
    """Plans subqueries and writes answers from the world, never from the network."""

    world: World
    completion_calls: int = 0
    cost_calls: int = 0
    kinds: list[str] = field(default_factory=list)

    def _by_text(self) -> dict[str, Question]:
        return {q.text: q for q in self.world.questions}

    async def completion(self, **kwargs: Any) -> Any:
        self.completion_calls += 1
        messages: list[dict[str, Any]] = kwargs["messages"]
        user = str(messages[-1]["content"])
        if user.startswith("Question: "):
            self.kinds.append("synthesize")
            text = self._synthesize(user)
        else:
            self.kinds.append("decompose")
            text = self._decompose(user)
        prompt = sum(words(str(m["content"])) for m in messages)
        usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=words(text))
        message = SimpleNamespace(content=text)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)

    def cost(self, _raw: Any) -> float:
        self.cost_calls += 1
        return 0.0

    def _decompose(self, question: str) -> str:
        q = self._by_text()[question]
        return json.dumps(list(q.subqueries))

    def _synthesize(self, user: str) -> str:
        head = _QUESTION_LINE.match(user)
        if head is None:
            raise ValueError("synthesize message is not in the expected shape")
        q = self._by_text()[head.group(1)]
        evidence = _DOC_MARK.findall(user)
        first, second = q.gold_doc_ids
        if second in evidence:
            cited = [d for d in (second, first) if d in evidence]
            return f"{q.answer_sentence}\nCITATIONS: {', '.join(cited)}"
        if first in evidence:
            return f"{q.bridge}\nCITATIONS: {first}"
        return f"{IDK}\nCITATIONS:"


async def refuse_completion(**_kwargs: Any) -> Any:
    raise CacheMiss("completion_fn was called: the entry is missing from the cache")


def refuse_cost(_raw: Any) -> float:
    raise CacheMiss("cost_fn was called: the entry is missing from the cache")


class CountingCache(LLMCache):
    """The real LLMCache, counting what it served and what it could not."""

    def __init__(self, directory: Any) -> None:
        super().__init__(directory)
        self.hits: list[str] = []
        self.misses: list[str] = []
        self.puts: list[str] = []
        self.keylog: list[tuple[str, str]] = []

    def key(self, *, model: str, messages: list[dict[str, Any]], **kw: Any) -> str:
        key = super().key(model=model, messages=messages, **kw)
        self.keylog.append((key, messages_digest(messages)))
        return key

    def peek(self, key: str) -> dict[str, Any]:
        """Read an entry without counting it as a hit (used to read the decomposition)."""
        value = super().get(key)
        if value is None:
            raise KeyError(key)
        return value

    def get(self, key: str) -> dict[str, Any] | None:
        value = super().get(key)
        (self.hits if value is not None else self.misses).append(key)
        return value

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.puts.append(key)
        super().put(key, value)


__all__ = [
    "IDK",
    "CacheMiss",
    "CountingCache",
    "ScriptedModel",
    "messages_digest",
    "refuse_completion",
    "refuse_cost",
    "words",
]
