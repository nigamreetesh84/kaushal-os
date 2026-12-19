"""Text utilities shared by every stage: normalisation, language, sentiment, slots, similarity."""
from __future__ import annotations

import re
import unicodedata

DEVANAGARI = re.compile(r"[\u0900-\u097F]")
TOKEN = re.compile(r"<[A-Z_]+>|\{[a-z_]+\}|[\w\u0900-\u097F₹]+", re.UNICODE)
ORDER_ID = re.compile(r"#?\b((?:KO|ORD|OD)-?\d{3,6})\b", re.IGNORECASE)
NUMBER = re.compile(r"(?:₹|rs\.?\s?|inr\s?)?\d+(?:[.,]\d+)?", re.IGNORECASE)
URL = re.compile(r"https?://\S+|\b[\w-]+\.(?:in|com|co)/\S*", re.IGNORECASE)

HINGLISH_MARKERS = {
    "hai", "hain", "kya", "mera", "meri", "mere", "kab", "nahi", "nahin", "bhai", "bhaiya", "aap",
    "karo", "kar", "kardo", "karna", "ho", "ka", "ki", "ke", "chahiye", "kitna", "kitne", "kaise",
    "se", "mein", "me", "hoga", "raha", "rahi", "aayega", "aaya", "gaya", "milega", "batao", "bata",
    "do", "dijiye", "kijiye", "haan", "ji", "abhi", "kal", "paisa", "paise", "wapas", "kyu", "kyun",
    "tak", "wala", "wali", "liye", "sakta", "sakte", "hoon", "hu", "tha", "thi", "yaar", "jaldi",
}

ANGRY_WORDS = {
    "worst", "pathetic", "useless", "fraud", "cheat", "cheater", "chor", "bakwas", "ghatiya",
    "disgusting", "horrible", "terrible", "scam", "bekar", "faltu", "shame", "angry", "furious",
    "nonsense", "बकवास", "घटिया", "धोखा", "fraudsters", "never again", "hopeless",
}

SENSITIVE_LEXICON = {
    "refund": ["refund", "paisa wapas", "paise wapas", "money back", "पैसे वापस", "रिफंड", "return my money"],
    "payment": ["payment", "upi", "debited", "deducted", "kat gaya", "kat gaye", "paid", "transaction",
                "भुगतान", "पेमेंट", "amount"],
    "legal": ["legal", "court", "lawyer", "police", "consumer forum", "consumer court", "notice", "वकील"],
    "medical": ["doctor", "medicine", "pregnant", "diabetes", "diabetic", "allergy", "allergic",
                "bp patient", "दवा", "डॉक्टर"],
}

ESCALATION_MENTIONS = ["legal", "consumer court", "consumer forum", "police", "lawyer", "fraud"]


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", text).strip()


def tokens(text: str) -> list[str]:
    return [t.lower() for t in TOKEN.findall(normalize(text))]


def detect_language(text: str) -> str:
    """Return 'hi' (Devanagari), 'hinglish' (romanised Hindi) or 'en'."""
    text = normalize(text)
    letters = [c for c in text if c.isalpha()]
    if letters and sum(1 for c in letters if DEVANAGARI.match(c)) / len(letters) > 0.3:
        return "hi"
    toks = set(tokens(text))
    hits = len(toks & HINGLISH_MARKERS)
    if hits >= 2 or (hits == 1 and len(toks) <= 4):
        return "hinglish"
    return "en"


def is_angry(text: str) -> bool:
    raw = normalize(text)
    low = raw.lower()
    if any(w in low for w in ANGRY_WORDS):
        return True
    if raw.count("!") >= 3:
        return True
    letters = [c for c in raw if c.isascii() and c.isalpha()]
    return len(letters) >= 12 and sum(c.isupper() for c in letters) / len(letters) > 0.7


def mentions(text: str, terms: list[str]) -> list[str]:
    low = normalize(text).lower()
    return [t for t in terms if t.lower() in low]


def sensitive_topics(text: str) -> set[str]:
    low = normalize(text).lower()
    return {topic for topic, words in SENSITIVE_LEXICON.items() if any(w in low for w in words)}


def canonical_order_id(raw: str) -> str:
    m = re.match(r"([A-Za-z]+)-?(\d+)", raw)
    return f"{m.group(1).upper()}-{m.group(2)}" if m else raw.upper()


def find_order_id(text: str) -> str | None:
    m = ORDER_ID.search(text or "")
    return canonical_order_id(m.group(1)) if m else None


def for_embedding(text: str) -> str:
    """Canonical form used for clustering and routing: lower-case, IDs and numbers abstracted."""
    t = normalize(text)
    t = ORDER_ID.sub(" ordid ", t)
    t = URL.sub(" urltok ", t)
    t = re.sub(r"<[A-Z_]+>", " ", t)
    t = re.sub(r"\d+", " 0 ", t)
    return re.sub(r"\s+", " ", t).strip().lower()


def facts(text: str) -> frozenset[str]:
    """Checkable facts in a reply: amounts/numbers, order IDs and link paths, placeholders kept."""
    t = normalize(text)
    found: set[str] = set()
    for u in URL.findall(t):
        parts = re.sub(r"[.,)]+$", "", u.lower().split("//")[-1]).split("/")
        found.add("url:" + "/".join(parts[:2]))
    t_no_url = URL.sub(" ", t)
    for oid in ORDER_ID.findall(t_no_url):
        found.add("oid:" + canonical_order_id(oid))
    t_no_ids = ORDER_ID.sub(" ", t_no_url)
    for n in re.findall(r"\d+(?:\.\d+)?", t_no_ids):
        found.add("num:" + n)
    for slot in re.findall(r"\{[a-z_]+\}", t):
        found.add("slot:" + slot)
    return frozenset(found)


def token_f1(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    from collections import Counter

    ca, cb = Counter(ta), Counter(tb)
    common = sum((ca & cb).values())
    if common == 0:
        return 0.0
    p, r = common / len(ta), common / len(tb)
    return 2 * p * r / (p + r)


def reply_match(draft: str, reference: str, min_f1: float = 0.3) -> bool:
    """Replay judgement: same checkable facts and overlapping wording.

    Owners paraphrase, so exact match is too strict; but a wrong price, ID or link is a miss.
    """
    return facts(draft) == facts(reference) and token_f1(draft, reference) >= min_f1
