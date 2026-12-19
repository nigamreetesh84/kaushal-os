"""Turn past owner replies into reusable templates, and fill them for a new message.

Slots:
  {order_id}       the order ID the customer gave
  {order_status}   filled by the get_order_status tool
  {customer_name}  the masked <NAME> placeholder, unmasked only at send time
"""
from __future__ import annotations

import re

from .text import ORDER_ID, canonical_order_id, find_order_id

STATUS_PHRASES = ["out for delivery", "delivered", "shipped", "packed"]
SLOT = re.compile(r"\{([a-z_]+)\}")


def slotify(customer: str, reply: str) -> str:
    out = reply.replace("<NAME>", "{customer_name}")
    oid = find_order_id(customer)
    if oid:
        def sub(m: re.Match) -> str:
            return "{order_id}" if canonical_order_id(m.group(1)) == oid else m.group(0)

        out = ORDER_ID.sub(sub, out)
    if "{order_id}" in out:
        for phrase in STATUS_PHRASES:
            pat = re.compile(rf"(?<![\w-]){re.escape(phrase)}(?![\w-])", re.IGNORECASE)
            if pat.search(out):
                out = pat.sub("{order_status}", out, count=1)
                break
    return out


def slots_in(template: str) -> set[str]:
    return set(SLOT.findall(template))


def available_slots(message: str, can_lookup_status: bool) -> dict[str, str | None]:
    oid = find_order_id(message)
    avail: dict[str, str | None] = {"customer_name": "<NAME>"}
    if oid:
        avail["order_id"] = oid
        if can_lookup_status:
            avail["order_status"] = None  # resolved by a tool call
    return avail


def fill(template: str, values: dict[str, str]) -> str:
    return SLOT.sub(lambda m: values.get(m.group(1), m.group(0)), template)
