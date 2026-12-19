"""Skill executor: draft a reply inside the skill's limits and enforce its tool policy.

Offline drafting is retrieval: pick the skill's closest past exchange whose slots can be filled
(an order-ID answer needs an order ID), prefer the customer's language, then fill the slots,
calling tools the skill allows. A small LLM can replace this step behind the same interface.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from .embeddings import TfidfEmbedder
from .llm import MemoryItem
from .skill_spec import Skill
from .slots import available_slots, fill, slots_in
from .synth import order_status_of
from .text import detect_language


class ToolPolicyError(Exception):
    def __init__(self, tool: str, reason: str):
        super().__init__(f"{tool}: {reason}")
        self.tool, self.reason = tool, reason


def mock_get_order_status(order_id: str) -> str:
    """Stands in for the shop's order system (Shopify etc.)."""
    return order_status_of(order_id)


DEFAULT_TOOLS: dict[str, Callable[..., str]] = {
    "get_order_status": mock_get_order_status,
    "create_draft": lambda text: text,
}


def check_tool(skill: Skill, tool: str, approved: bool = False) -> None:
    t = skill.tools
    if tool in t.forbidden:
        raise ToolPolicyError(tool, "forbidden for this skill")
    if tool in t.needs_approval and not approved:
        raise ToolPolicyError(tool, "needs owner approval")
    if tool not in t.allowed and tool not in t.needs_approval:
        raise ToolPolicyError(tool, "not listed for this skill")


@dataclass
class Draft:
    text: str
    source_conv: str | None
    similarity: float
    lang: str
    tools_called: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)


class Executor:
    def __init__(self, tools: dict[str, Callable[..., str]] | None = None):
        self.tools = tools or DEFAULT_TOOLS
        self._index: dict[tuple[str, str], tuple[TfidfEmbedder, object, list[MemoryItem]]] = {}

    def call(self, skill: Skill, tool: str, *args, approved: bool = False) -> str:
        check_tool(skill, tool, approved)
        return self.tools[tool](*args)

    def _idx(self, skill: Skill, memory: list[MemoryItem]):
        key = (skill.skill, skill.version)
        if key not in self._index:
            items = memory or [MemoryItem(f"example-{i}", e.in_, e.out, detect_language(e.in_))
                               for i, e in enumerate(skill.examples)]
            emb = TfidfEmbedder().fit([m.message for m in items] + [m.template for m in items])
            self._index[key] = (emb, emb.sparse([m.message for m in items]), items)
        return self._index[key]

    def forget(self, name: str) -> None:
        for k in [k for k in self._index if k[0] == name]:
            del self._index[k]

    def draft(self, skill: Skill, memory: list[MemoryItem], message: str) -> Draft:
        emb, X, items = self._idx(skill, memory)
        lang = detect_language(message)
        sims = (X @ emb.sparse([message]).T).toarray().ravel()
        can_status = "get_order_status" in skill.tools.allowed
        avail = available_slots(message, can_status)
        score = sims + np.array([0.15 if it.lang == lang else 0.0 for it in items])
        blocked: list[str] = []
        for j in np.argsort(-score):
            needed = slots_in(items[j].template)
            if needed <= set(avail):
                chosen = int(j)
                break
        else:
            chosen = int(np.argmax(score))
        it = items[chosen]
        values = {k: v for k, v in avail.items() if v is not None}
        called = []
        if "order_status" in slots_in(it.template) and "order_id" in avail:
            try:
                values["order_status"] = self.call(skill, "get_order_status", avail["order_id"])
                called.append("get_order_status")
            except ToolPolicyError as e:
                blocked.append(f"{e.tool}: {e.reason}")
        values["customer_name"] = "<NAME>"
        text = fill(it.template, values)
        unresolved = sorted(slots_in(text))
        return Draft(text, it.conv_id, float(sims[chosen]), lang, called, blocked, unresolved)
