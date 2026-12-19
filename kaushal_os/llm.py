"""Model back-ends behind one small interface.

Offline (default): no network, no API key. The "large model" stand-in is a k-nearest-neighbour
vote over every approved skill's evidence; it is charged at the large-model price in the cost
model so cost numbers reflect what a real fallback call would cost.

Claude (optional): set KAUSHAL_LLM=claude and have Anthropic credentials available
(`ant auth login` or ANTHROPIC_API_KEY), plus `pip install anthropic`. It is written to the
documented Messages API but was NOT exercised in this prototype's measured runs.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from .embeddings import TfidfEmbedder


@dataclass
class Candidate:
    name: str
    title: str
    examples: list[str]


@dataclass
class MemoryItem:
    conv_id: str
    message: str  # masked customer text
    template: str  # masked owner reply with slots like {order_id}
    lang: str


class LargeModel(Protocol):
    name: str

    def fit(self, memories: dict[str, list[MemoryItem]]) -> None: ...

    def classify(self, message: str, candidates: list[Candidate]) -> tuple[str | None, float]: ...


class OfflineLargeModel:
    """kNN stand-in for a frontier model: wider context (all evidence), weighted vote."""
    name = "offline-knn"

    def __init__(self, k: int = 9, min_similarity: float = 0.30):
        self.k, self.min_similarity = k, min_similarity
        self.emb: TfidfEmbedder | None = None
        self.labels: list[str] = []
        self.X = None

    def fit(self, memories: dict[str, list[MemoryItem]]) -> None:
        texts, labels = [], []
        for name, items in memories.items():
            for it in items:
                texts.append(it.message)
                labels.append(name)
        self.labels = labels
        if not texts:
            self.emb = None
            return
        self.emb = TfidfEmbedder().fit(texts)
        self.X = self.emb.sparse(texts)

    def classify(self, message: str, candidates: list[Candidate]) -> tuple[str | None, float]:
        if self.emb is None:
            return None, 0.0
        sims = (self.X @ self.emb.sparse([message]).T).toarray().ravel()
        top = np.argsort(-sims)[: self.k]
        if sims[top[0]] < self.min_similarity:
            return None, float(sims[top[0]])
        votes: dict[str, float] = {}
        for i in top:
            votes[self.labels[i]] = votes.get(self.labels[i], 0.0) + max(sims[i], 0.0)
        best = max(votes, key=votes.get)
        share = votes[best] / (sum(votes.values()) or 1.0)
        return best, float(share * min(1.0, sims[top[0]] / 0.6))


class ClaudeModel:  # pragma: no cover - needs network and credentials
    """Claude via the official Anthropic SDK. Used as the large fallback (and optionally to
    summarise clusters). Model and effort are configurable; defaults follow current guidance."""
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "low"):
        import anthropic  # noqa: WPS433

        self.client = anthropic.Anthropic()
        self.model = model or os.environ.get("KAUSHAL_CLAUDE_MODEL", "claude-opus-5-5")
        self.effort = effort

    def fit(self, memories):
        return None

    def _ask(self, system: str, user: str, max_tokens: int = 1024) -> str:
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": user}],
        )
        if resp.stop_reason == "refusal":
            return ""
        return "".join(b.text for b in resp.content if b.type == "text")

    def classify(self, message: str, candidates: list[Candidate]) -> tuple[str | None, float]:
        menu = "\n".join(f"- {c.name}: {c.title}. e.g. " + " | ".join(c.examples[:3]) for c in candidates)
        system = ("You route customer messages for a small Indian business to one of its approved skills. "
                  "Messages may be English, Hindi or Hinglish. Reply with JSON only: "
                  '{"skill": "<name or none>", "confidence": <0..1>}.')
        out = self._ask(system, f"Skills:\n{menu}\n\nMessage: {message}", max_tokens=256)
        try:
            data = json.loads(out[out.find("{"): out.rfind("}") + 1])
            name = data.get("skill")
            names = {c.name for c in candidates}
            return (name if name in names else None), float(data.get("confidence", 0.0))
        except (ValueError, TypeError):
            return None, 0.0

    def draft(self, instructions: list[str], examples: list[tuple[str, str]], message: str) -> str:
        shots = "\n".join(f"Customer: {a}\nOwner: {b}" for a, b in examples)
        system = ("You draft WhatsApp replies for a small business owner, in the customer's language. "
                  "Follow the skill instructions. Never promise refunds, prices or delivery dates "
                  "that are not in the examples. Keep placeholders like <NAME> as they are.\n"
                  "Instructions:\n- " + "\n- ".join(instructions))
        return self._ask(system, f"{shots}\nCustomer: {message}\nOwner:", max_tokens=400).strip()


def large_model_from_env() -> LargeModel:
    if os.environ.get("KAUSHAL_LLM", "offline").lower() == "claude":
        return ClaudeModel()
    return OfflineLargeModel()
