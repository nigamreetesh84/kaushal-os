"""PII masking. Runs before anything is stored, embedded or sent to a model.

mask() returns the masked text and an in-memory vault (placeholder -> original). The vault is
never persisted; it exists only so a live reply can be addressed to the right person at send time.
Order IDs are business identifiers, not PII, and are kept.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Order matters: more specific patterns first.
PATTERNS: list[tuple[str, re.Pattern]] = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("UPI", re.compile(r"\b[\w.-]{2,}@(?:ok)?[a-z]{2,12}\b(?!\.)", re.IGNORECASE)),
    ("CARD", re.compile(r"\b(?:\d{4}[\s-]?){3}\d{4}\b")),
    ("AADHAAR", re.compile(r"\b[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}\b")),
    ("PHONE", re.compile(r"(?<![\w-])(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("PINCODE", re.compile(r"(?i)\bpin(?:\s?code)?[\s:-]*(\d{6})\b")),
]

NAME_CUES = [
    re.compile(r"\b(?:[Mm]y name is|[Tt]his is|I am|I'm)\s+([A-Z][a-z]{2,15}(?:\s[A-Z][a-z]{2,15})?)"),
    re.compile(r"(?i)\bmera naam\s+([A-Za-z]{3,15})"),
    re.compile(r"\b[Mm]ain\s+([A-Z][a-z]{2,15})\s+(?:bol|baat)"),
    re.compile(r"मेरा नाम\s+([\u0900-\u097F]{2,15})"),
    # sign-off at the end of a message: "... - rohit sharma pls"
    re.compile(r"\s[-\u2013]\s([A-Za-z]{3,15}(?:\s[A-Za-z]{2,15})?)(?=\s*(?:pls|please|thanks|thank you|asap)?"
               r"\s*[?!.\U0001F64F]*\s*$)"),
]
NOT_NAMES = {"here", "not", "very", "sorry", "fine", "good", "waiting", "from", "the", "your",
             "customer", "interested", "looking", "trying", "unable", "still", "also", "going"}


@dataclass
class Masked:
    text: str
    vault: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


def mask(text: str, known_names: list[str] | None = None) -> Masked:
    vault: dict[str, str] = {}
    counts: dict[str, int] = {}
    reverse: dict[str, str] = {}

    def placeholder(kind: str, value: str) -> str:
        key = (kind, value.strip().lower())
        if key in reverse:
            return reverse[key]
        counts[kind] = counts.get(kind, 0) + 1
        ph = f"<{kind}>" if counts[kind] == 1 else f"<{kind}_{counts[kind]}>"
        reverse[key] = ph
        vault[ph] = value.strip()
        return ph

    out = text or ""
    def replace(m: re.Match, kind: str) -> str:
        if m.re.groups:  # only the captured part is PII; keep the cue word ("pincode")
            whole, s0 = m.group(0), m.start(0)
            return whole[: m.start(1) - s0] + placeholder(kind, m.group(1)) + whole[m.end(1) - s0 :]
        return placeholder(kind, m.group(0))

    for kind, pat in PATTERNS:
        out = pat.sub(lambda m, k=kind: replace(m, k), out)

    names = {n.strip() for n in (known_names or []) if n and len(n.strip()) >= 3}
    for cue in NAME_CUES:
        for m in cue.finditer(out):
            cand = m.group(1).strip()
            if cand.split()[0].lower() not in NOT_NAMES:
                names.add(cand)
    for name in sorted(names, key=len, reverse=True):
        # whole name, then first name alone
        for variant in dict.fromkeys([name, name.split()[0]]):
            if len(variant) < 3:
                continue
            pat = re.compile(rf"(?<![\w<]){re.escape(variant)}(?![\w>])", re.IGNORECASE)
            out = pat.sub(lambda m: placeholder("NAME", name), out)
    # "<NAME> Verma": a capitalised word right after a masked first name is usually the surname
    out = re.sub(r"(<NAME(?:_\d+)?>)\s+(?!(?:How|What|Your|Please|Thanks|The|Is|I|Can|Order|Hi|Ji)\b)[A-Z][a-z]{2,15}\b",
                 r"\1", out)
    return Masked(out, vault, counts)


def unmask(text: str, vault: dict[str, str]) -> str:
    for ph in sorted(vault, key=len, reverse=True):
        text = text.replace(ph, vault[ph])
    return text


def leaked_pii(text: str) -> list[str]:
    """Return PII-looking substrings still present (used by tests and the audit)."""
    hits = []
    for kind, pat in PATTERNS:
        hits += [f"{kind}:{m.group(0)}" for m in pat.finditer(text or "")]
    return hits
