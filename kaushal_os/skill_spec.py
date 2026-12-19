"""The open "Kaushal Skill" format (v0.1): schema, YAML I/O and governance validator.

A skill is data, not a model: intents it answers, the evidence it was learned from, how much
trust it has earned, which tools it may use, when it must hand over to a human, and examples.
"""
from __future__ import annotations

import json
import re
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import SKILL_FORMAT_VERSION
from .text import sensitive_topics

Language = Literal["en", "hi", "hinglish"]
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")

# Tools that move money, change prices or make promises. They can never be "allowed"
# (auto-run); at most they wait for approval.
RESTRICTED_TOOLS = {"issue_refund", "change_price", "promise_delivery_date", "make_payment",
                    "cancel_order", "apply_discount"}
SENSITIVE_TOPICS = {"refund", "payment", "legal", "medical"}


class Trigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intents: list[str] = Field(min_length=1)
    min_confidence: float = Field(0.6, ge=0.0, le=1.0)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    learned_from: int = Field(ge=0, description="Past conversations this skill was learned from")
    coverage: float = Field(ge=0.0, le=1.0, description="Share of mined conversation volume")
    holdout_accuracy: float | None = Field(None, ge=0.0, le=1.0,
                                           description="Router accuracy on held-out chats of this skill")
    answer_consistency: float | None = Field(None, ge=0.0, le=1.0,
                                             description="Share of evidence chats where the owner gave the usual answer")
    sample_conversation_ids: list[str] = Field(default_factory=list)


class Tools(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed: list[str] = Field(default_factory=list)
    needs_approval: list[str] = Field(default_factory=list)
    forbidden: list[str] = Field(default_factory=list)


class EscalateRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sentiment: Literal["angry"] | None = None
    mentions: list[str] | None = None

    @model_validator(mode="after")
    def one_condition(self):
        if self.sentiment is None and not self.mentions:
            raise ValueError("escalate_if entry needs 'sentiment' or 'mentions'")
        return self


class Example(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    in_: str = Field(alias="in", min_length=1)
    out: str = Field(min_length=1)


class ChangeLogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    note: str


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    kaushal_format: str = SKILL_FORMAT_VERSION
    skill: str = Field(pattern=r"^[a-z][a-z0-9_]{2,63}$")
    title: str = ""
    version: str = "0.1.0"
    owner: str
    origin: Literal["mined", "authored", "marketplace"] = "mined"
    trust_rung: int = Field(0, ge=0, le=3)
    category: Literal["general", "sensitive"] = "general"
    sensitive_topics: list[str] = Field(default_factory=list)
    language: list[Language] = Field(min_length=1)
    trigger: Trigger
    evidence: Evidence
    instructions: list[str] = Field(min_length=1)
    tools: Tools = Field(default_factory=Tools)
    escalate_if: list[EscalateRule] = Field(default_factory=list)
    examples: list[Example] = Field(min_length=1)
    changelog: list[ChangeLogEntry] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def semver(cls, v: str) -> str:
        if not SEMVER.match(v):
            raise ValueError("version must be MAJOR.MINOR.PATCH")
        return v

    def to_yaml(self) -> str:
        return dump_yaml(self)

    @property
    def is_sensitive(self) -> bool:
        return self.category == "sensitive"


def dump_yaml(skill: Skill) -> str:
    data = skill.model_dump(by_alias=True, exclude_none=True)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


def load_yaml(text: str) -> Skill:
    return Skill.model_validate(yaml.safe_load(text))


def json_schema() -> dict:
    schema = Skill.model_json_schema(by_alias=True)
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = f"https://kaushal.dev/schema/skill/{SKILL_FORMAT_VERSION}"
    schema["title"] = "Kaushal Skill"
    return schema


def bump(version: str, part: Literal["major", "minor", "patch"] = "minor") -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


class ValidationReport(BaseModel):
    ok: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    skill: Skill | None = None


def validate(data: dict | str, max_sensitive_rung: int = 2) -> ValidationReport:
    """Schema validation plus governance rules. Errors block approval; warnings are shown."""
    if isinstance(data, str):
        try:
            data = yaml.safe_load(data)
        except yaml.YAMLError as e:
            return ValidationReport(ok=False, errors=[f"not valid YAML: {e}"])
    if not isinstance(data, dict):
        return ValidationReport(ok=False, errors=["a skill must be a YAML mapping"])
    try:
        skill = Skill.model_validate(data)
    except ValidationError as e:
        errs = [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
        return ValidationReport(ok=False, errors=errs)

    errors, warnings = [], []
    t = skill.tools
    for a, b, an, bn in [(t.allowed, t.needs_approval, "allowed", "needs_approval"),
                         (t.allowed, t.forbidden, "allowed", "forbidden"),
                         (t.needs_approval, t.forbidden, "needs_approval", "forbidden")]:
        both = set(a) & set(b)
        if both:
            errors.append(f"tools {sorted(both)} appear in both {an} and {bn}")
    bad = set(t.allowed) & RESTRICTED_TOOLS
    if bad:
        errors.append(f"restricted tools {sorted(bad)} can never be in tools.allowed")

    unknown_topics = set(skill.sensitive_topics) - SENSITIVE_TOPICS
    if unknown_topics:
        errors.append(f"unknown sensitive_topics {sorted(unknown_topics)}")
    if skill.category == "sensitive" and skill.trust_rung > max_sensitive_rung:
        errors.append(f"sensitive skills cannot pass rung {max_sensitive_rung} (has {skill.trust_rung})")
    if skill.category == "sensitive" and not skill.sensitive_topics:
        errors.append("category 'sensitive' needs sensitive_topics")

    text = " ".join(skill.instructions + [e.in_ + " " + e.out for e in skill.examples])
    seen = sensitive_topics(text) - set(skill.sensitive_topics)
    if seen and skill.category == "general":
        warnings.append(f"examples/instructions mention {sorted(seen)}; consider category 'sensitive'")

    if skill.origin == "marketplace" and skill.trust_rung != 0:
        errors.append("marketplace skills must arrive at rung 0 and earn trust on your own traffic")
    if skill.trust_rung == 3 and "send_message" in t.forbidden:
        errors.append("rung 3 (auto) is meaningless while send_message is forbidden")
    if len(skill.examples) < 3:
        warnings.append("fewer than 3 examples; drafts will be weak")
    if not any(r.sentiment == "angry" for r in skill.escalate_if):
        warnings.append("no 'sentiment: angry' escalation; angry customers are escalated globally anyway")
    if skill.evidence.learned_from == 0 and skill.origin == "mined":
        errors.append("a mined skill needs evidence (learned_from > 0)")
    return ValidationReport(ok=not errors, errors=errors, warnings=warnings, skill=skill if not errors else None)


def write_schema(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(json_schema(), f, indent=2, ensure_ascii=False)
