"""Channels: where history comes from and where replies go.

Implemented: WhatsApp "Export chat" text files and JSONL (both offline).
Stubbed: WhatsApp Business Cloud API and Gmail. They need Meta / Google sign-ups and OAuth,
which this prototype does not do; they raise NotConfigured until someone wires them up.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Protocol

from .pii import mask


@dataclass
class Message:
    sender: str
    role: str  # "customer" | "business"
    text: str
    ts: datetime


@dataclass
class Thread:
    """One conversation, already PII-masked. Raw text is never kept on this object."""
    conv_id: str
    customer_key: str  # a hash, not the phone number
    messages: list[Message]
    label: dict = field(default_factory=dict)  # synthetic ground truth, evaluation only

    def first_exchange(self) -> tuple[str, str] | None:
        """Customer text before the first business reply, and that reply."""
        asked: list[str] = []
        for m in self.messages:
            if m.role == "customer":
                asked.append(m.text)
            elif asked:
                return " ".join(asked), m.text
        return None


class NotConfigured(RuntimeError):
    pass


class Channel(Protocol):
    name: str

    def history(self) -> Iterable[Thread]: ...

    def send(self, to: str, text: str) -> str: ...


# WhatsApp exports differ by phone OS and locale. Two common shapes:
#   12/03/2026, 10:15 am - Priya (98...): text           (Android)
#   [12/03/26, 10:15:32 AM] Priya: text                  (iOS)
ANDROID = re.compile(r"^(\d{1,2}/\d{1,2}/\d{2,4}),\s(\d{1,2}:\d{2}(?::\d{2})?)\s?([ap]\.?m\.?)?\s-\s([^:]+):\s(.*)$",
                     re.IGNORECASE)
IOS = re.compile(r"^\[(\d{1,2}/\d{1,2}/\d{2,4}),\s(\d{1,2}:\d{2}(?::\d{2})?)\s?([ap]\.?m\.?)?\]\s([^:]+):\s(.*)$",
                 re.IGNORECASE)


def _parse_ts(date: str, time: str, ampm: str | None) -> datetime:
    d, m, y = (int(x) for x in date.split("/"))
    if y < 100:
        y += 2000
    parts = [int(x) for x in time.split(":")]
    hh, mm = parts[0], parts[1]
    if ampm:
        a = ampm.lower().replace(".", "")
        if a == "pm" and hh != 12:
            hh += 12
        if a == "am" and hh == 12:
            hh = 0
    return datetime(y, m, d, hh, mm)


def _customer_key(sender: str) -> str:
    import hashlib

    return hashlib.sha256(sender.strip().lower().encode()).hexdigest()[:12]


def _sender_names(sender: str) -> list[str]:
    name = re.sub(r"\(.*?\)", "", sender).strip()
    return [name] if name and not re.fullmatch(r"[+\d\s-]+", name) else []


def parse_whatsapp_export(text: str, business_name: str, gap_hours: float = 12.0,
                          id_prefix: str = "wa") -> list[Thread]:
    """Parse an export into masked threads. Messages from `business_name` are the business side."""
    raw: list[tuple[datetime, str, str]] = []
    for line in text.splitlines():
        line = line.replace("\u200e", "").rstrip()
        m = ANDROID.match(line) or IOS.match(line)
        if m:
            date, time, ampm, sender, body = m.groups()
            raw.append((_parse_ts(date, time, ampm), sender.strip(), body))
        elif raw and line:
            ts, sender, body = raw[-1]
            raw[-1] = (ts, sender, body + "\n" + line)
    # group per customer, split on long gaps
    by_customer: dict[str, list[tuple[datetime, str, str]]] = {}
    current_customer: str | None = None
    for ts, sender, body in raw:
        if body.strip() in ("<Media omitted>", "This message was deleted"):
            continue
        if sender != business_name:
            current_customer = sender
        if current_customer is None:
            continue
        by_customer.setdefault(current_customer, []).append((ts, sender, body))
    threads: list[Thread] = []
    for cust, msgs in by_customer.items():
        names = _sender_names(cust)
        chunk: list[Message] = []
        last: datetime | None = None
        for ts, sender, body in msgs:
            if last and ts - last > timedelta(hours=gap_hours) and chunk:
                threads.append(_mk_thread(chunk, cust, id_prefix, len(threads)))
                chunk = []
            role = "business" if sender == business_name else "customer"
            chunk.append(Message("business" if role == "business" else "customer", role,
                                 mask(body, names).text, ts))
            last = ts
        if chunk:
            threads.append(_mk_thread(chunk, cust, id_prefix, len(threads)))
    return sorted(threads, key=lambda t: t.messages[0].ts)


def _mk_thread(chunk: list[Message], cust: str, prefix: str, n: int) -> Thread:
    return Thread(f"{prefix}-{n:06d}", _customer_key(cust), chunk)


def threads_from_jsonl(lines: Iterable[str]) -> list[Thread]:
    """Read the JSONL written by synth.write_jsonl (or any tool producing the same shape)."""
    out = []
    for line in lines:
        if not line.strip():
            continue
        d = json.loads(line)
        names = [d.get("customer_name", "")]
        msgs = [Message(t["role"], t["role"], mask(t["text"], names).text, datetime.fromisoformat(t["ts"]))
                for t in d["turns"]]
        out.append(Thread(d["conv_id"], _customer_key(d.get("customer_phone", d["conv_id"])), msgs,
                          d.get("label", {})))
    return out


class WhatsAppCloudChannel:
    """Placeholder for the WhatsApp Business Cloud API (needs a Meta business account,
    a verified number and a webhook). Not wired up in this prototype."""
    name = "whatsapp_cloud"

    def __init__(self, phone_number_id: str | None = None, token: str | None = None):
        self.phone_number_id, self.token = phone_number_id, token

    def history(self):
        raise NotConfigured("The Cloud API only delivers messages going forward; import history from chat exports.")

    def send(self, to: str, text: str) -> str:
        raise NotConfigured("WhatsApp Cloud API is not connected in this prototype.")


class GmailChannel:
    """Placeholder for Gmail via OAuth. Not wired up in this prototype."""
    name = "gmail"

    def history(self):
        raise NotConfigured("Gmail OAuth is not connected in this prototype.")

    def send(self, to: str, text: str) -> str:
        raise NotConfigured("Gmail OAuth is not connected in this prototype.")


class OutboxChannel:
    """Offline channel: 'sent' replies are written to a list (used by the demo and tests)."""
    name = "outbox"

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def history(self):
        return []

    def send(self, to: str, text: str) -> str:
        self.sent.append((to, text))
        return f"outbox-{len(self.sent)}"
