"""Synthetic organisation for the enterprise console: Sahyog Finance, an NBFC with two branches.

Everything is invented. Simulated people (marked "simulated" in the audit log) review the mined
skills, handle live customer messages and decide some promotion requests, so the console opens
with real queues, approval chains, diffs and audit history to look at.
"""
from __future__ import annotations

import json
import time
from datetime import datetime

from .channels import threads_from_jsonl
from .demo import SimOwner, owner_reviews_proposals
from .governance import Actor, Governance, acting
from .synth import Generator

ORG_USERS = [
    ("Asha Kulkarni", "asha.owner@sahyog.example", "owner", ["*"]),
    ("Ravi Menon", "ravi.reviewer@sahyog.example", "reviewer", ["sahyog_pune"]),
    ("Fatima Shaikh", "fatima.reviewer@sahyog.example", "reviewer", ["sahyog_nagpur"]),
    ("Kiran Rao", "kiran.compliance@sahyog.example", "compliance", ["*"]),
    ("Dev Patil", "it.admin@sahyog.example", "admin", ["*"]),
]
BRANCHES = [  # tenant, history seed, past chats, live messages
    ("sahyog_pune", 11, 1600, 1100),
    ("sahyog_nagpur", 12, 1200, 600),
]


def _sim(user: dict) -> Actor:
    return Actor(user["id"], user["name"] + " (simulated)", user["role"], user["email"], simulated=True)


def build(gov: Governance, eng, branches=BRANCHES) -> dict:
    t0 = time.time()
    users = {}
    for t, *_ in branches:
        gov.register_enterprise(t)
    for name, email, role, tenants in ORG_USERS:
        users[email] = gov.add_user(email, name, role, tenants)
    compliance = _sim(users["kiran.compliance@sahyog.example"])
    out = {"branches": []}
    for tenant, seed, hist_n, live_n in branches:
        revs = [u for u in users.values() if u["role"] == "reviewer"]
        reviewer = _sim(next((u for u in revs if tenant in u["tenants"]), revs[0]))
        e = eng(tenant)
        gen = Generator("nbfc", seed)
        history = gen.history(hist_n, datetime(2026, 1, 1), days=270)
        for c in history:
            c.tenant = tenant
        threads = threads_from_jsonl(json.dumps(c.to_dict(), ensure_ascii=False) for c in history)
        with acting(reviewer):
            e.import_threads(threads)
            e.mine()
            review = owner_reviews_proposals(e, {c.conv_id: c.label for c in history}, [])
        owner = SimOwner(seed)
        live = Generator("nbfc", seed + 100).live(live_n, datetime(2026, 11, 2))
        decided = 0
        for i, conv in enumerate(live):
            with acting(reviewer):
                r = e.handle(conv.turns[0]["text"], customer=conv.customer_phone,
                             customer_names=[conv.customer_name], conv_id=conv.conv_id,
                             ts=datetime.fromisoformat(conv.ts))
                if i >= live_n - 12:
                    continue  # leave the newest messages in the review queue for people to try
                if r["action"] in ("draft", "approve"):
                    _, text = owner.judge(conv, r["draft"])
                    e.owner_act(r["draft_id"], text, customer=conv.customer_phone)
                elif r["action"] in ("shadow", "escalated", "unknown"):
                    e.owner_act(r["draft_id"], owner.own_reply(conv), customer=conv.customer_phone)
            # simulated people work the approval queue now and then, leaving the latest ones open
            if i in (live_n // 3, 2 * live_n // 3):
                for req in gov.requests(tenant, "pending"):
                    with acting(reviewer):
                        req = gov.decide(e, req["id"], reviewer, True, "evidence looks fine")
                    if req["status"] == "pending" and i == live_n // 3:  # second step of a longer chain
                        with acting(compliance):
                            gov.decide(e, req["id"], compliance, True, "replay accuracy acceptable")
                    decided += 1
        # leave the reviewer step of the bigger moves done, so compliance has requests to decide
        for req in gov.requests(tenant, "pending"):
            if req["to_rung"] >= 2:
                with acting(reviewer):
                    gov.decide(e, req["id"], reviewer, True, "drafts are consistently right")
                decided += 1
        rungs = [0, 0, 0, 0]
        for h in e.store.heads(tenant, "approved"):
            rungs[h["rung"]] += 1
        out["branches"].append({"tenant": tenant, "past_chats": hist_n, "live_messages": live_n,
                                "approved_skills": review["approved"], "skills_by_level": rungs,
                                "promotion_requests_decided": decided,
                                "promotion_requests_pending": len(gov.requests(tenant, "pending"))})
    out["users"] = [{"name": n, "email": e, "role": r, "branches": t} for n, e, r, t in ORG_USERS]
    out["seconds"] = round(time.time() - t0, 1)
    return out
