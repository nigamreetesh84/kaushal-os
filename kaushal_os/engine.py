"""Kaushal OS engine for one tenant: import -> mine -> approve -> route -> act by trust rung ->
learn from edits -> replay-gated diffs -> rollback. Every reply is written to the audit log."""
from __future__ import annotations

import json
import random
import re
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime

from .channels import Channel, OutboxChannel, Thread
from .config import Settings
from .executor import Executor, ToolPolicyError, check_tool
from .llm import LargeModel, MemoryItem, OfflineLargeModel
from .miner import MiningResult, mine
from .pii import mask, unmask
from .router import Router
from .skill_spec import ChangeLogEntry, Example, Skill, bump, load_yaml, validate
from .slots import slotify
from .store import Store, fresh_stats
from .text import (detect_language, facts, find_order_id, is_angry, mentions, normalize, reply_match,
                   token_f1)

RUNG_ACTION = {0: "shadow", 1: "draft", 2: "approve", 3: "auto"}


def classify_edit(draft: str, final: str) -> str:
    if normalize(draft).lower() == normalize(final).lower():
        return "unchanged"
    if reply_match(draft, final, min_f1=0.5):
        return "minor"
    return "major"


def is_misroute(final: str, memory: list[MemoryItem], min_f1: float = 0.45) -> bool:
    """The owner's reply looks like nothing this skill has ever said: a different question,
    not a correction of this skill."""
    probe = final.replace("<NAME>", "{customer_name}")
    best = max((token_f1(probe, m.template) for m in memory[:300]), default=0.0)
    return best < min_f1


def edit_signature(draft: str, final: str) -> str:
    d, f = facts(draft), facts(final)
    removed, added = sorted(d - f), sorted(f - d)
    if not removed and not added:
        return "style"
    return json.dumps({"removed": removed, "added": added})


class Engine:
    def __init__(self, tenant: str, store: Store | None = None, settings: Settings | None = None,
                 large: LargeModel | None = None, channel: Channel | None = None, seed: int = 0):
        self.tenant = tenant
        self.store = store or Store()
        self.s = settings or Settings()
        self.large = large if large is not None else OfflineLargeModel()
        self.channel = channel or OutboxChannel()
        self.router = Router(self.s.router, self.s.cost, self.large)
        self.executor = Executor()
        self.rng = random.Random(seed)
        self._vaults: dict[int, dict[str, str]] = {}
        self._router_dirty = True
        self.last_mining: MiningResult | None = None

    # ------------------------------------------------------------------ import & mining ------
    def import_threads(self, threads: list[Thread], replay_size: int | None = None) -> dict:
        """Store masked history. A random, frozen slice is held out of mining for replay tests."""
        replay_size = self.s.learning.replay_size if replay_size is None else replay_size
        rows, ids = [], []
        for th in threads:
            ex = th.first_exchange()
            if ex:
                ids.append(th.conv_id)
                rows.append([th.conv_id, ex[0], ex[1], th.messages[0].ts.isoformat(), th.label, 0])
        frozen = set(self.rng.sample(ids, min(replay_size, len(ids) // 5)))
        for r in rows:
            r[5] = 1 if r[0] in frozen else 0
        self.store.add_history(self.tenant, [tuple(r) for r in rows])
        self.store.audit(self.tenant, "import", detail={"threads": len(threads), "pairs": len(rows),
                                                        "frozen_for_replay": len(frozen)})
        return {"threads": len(threads), "pairs": len(rows), "frozen_for_replay": len(frozen)}

    def mine(self) -> MiningResult:
        rows = self.store.q("SELECT * FROM history WHERE tenant=? AND frozen=0", (self.tenant,))
        threads = [Thread(r["conv_id"], "", _msgs(r), json.loads(r["label"] or "{}")) for r in rows]
        res = mine(threads, self.tenant, self.s.miner)
        existing = {h["name"] for h in self.store.heads(self.tenant)}
        for p in res.proposals:
            if p.skill.skill in existing:
                p.skill.skill = f"{p.skill.skill}_new"[:60]
                p.skill.trigger.intents = [p.skill.skill]
            self.store.save_skill(p.skill, p.memory, "proposed")
        self.store.audit(self.tenant, "mine", detail={"proposals": len(res.proposals), "pairs": res.total_pairs,
                                                      "noise": len(res.noise_ids),
                                                      "escalation_chats": len(res.escalation_ids)})
        self.last_mining = res
        return res

    # ------------------------------------------------------------------ owner on skills -------
    def approve(self, name: str) -> Skill:
        sk = self.store.skill(self.tenant, name)
        rep = validate(sk.model_dump(by_alias=True), self.s.trust.sensitive_max_rung)
        if not rep.ok:
            raise ValueError("; ".join(rep.errors))
        self.store.set_head(self.tenant, name, status="approved")
        self.store.audit(self.tenant, "approve", skill=name, version=sk.version, rung=sk.trust_rung)
        self._router_dirty = True
        return sk

    def reject(self, name: str) -> None:
        self.store.set_head(self.tenant, name, status="rejected")
        self.store.audit(self.tenant, "reject", skill=name)
        self._router_dirty = True

    def rename(self, name: str, new: str, title: str | None = None) -> Skill:
        sk = self.store.skill(self.tenant, name)
        if self.store.head(self.tenant, new):
            raise ValueError(f"{new} already exists")
        h = self.store.head(self.tenant, name)
        sk.skill, sk.trigger.intents = new, [new]
        if title:
            sk.title = title
        rep = validate(sk.model_dump(by_alias=True))
        if not rep.ok:
            raise ValueError("; ".join(rep.errors))
        self.store.save_skill(sk, self.store.memory(self.tenant, name), h["status"], note=f"renamed from {name}")
        self.store.set_head(self.tenant, new, stats=json.loads(h["stats"]), rung=h["rung"])
        self.store.delete_head(self.tenant, name)
        self.store.audit(self.tenant, "rename", skill=new, detail={"from": name})
        self._router_dirty = True
        return sk

    def merge(self, keep: str, absorb: str) -> Skill:
        """Owner merges two proposals that are the same question (e.g. Hindi and English halves)."""
        a, b = self.store.skill(self.tenant, keep), self.store.skill(self.tenant, absorb)
        mem = self.store.memory(self.tenant, keep) + self.store.memory(self.tenant, absorb)
        a.version = bump(a.version)
        a.language = sorted(set(a.language) | set(b.language))
        a.evidence.learned_from += b.evidence.learned_from
        a.evidence.coverage = round(min(1.0, a.evidence.coverage + b.evidence.coverage), 4)
        a.examples = (a.examples + [e for e in b.examples if e.in_ not in {x.in_ for x in a.examples}])[:12]
        for ins in b.instructions:
            if ins not in a.instructions:
                a.instructions.insert(-2, ins)
        a.trust_rung = min(a.trust_rung, b.trust_rung)
        if b.is_sensitive:
            a.category, a.sensitive_topics = "sensitive", sorted(set(a.sensitive_topics) | set(b.sensitive_topics))
        a.changelog.append(ChangeLogEntry(version=a.version, note=f"merged {absorb}"))
        status = self.store.head(self.tenant, keep)["status"]
        self.store.save_skill(a, mem, status, note=f"merged {absorb}")
        self.store.set_head(self.tenant, keep, rung=a.trust_rung)
        self.store.set_head(self.tenant, absorb, status="merged")
        self.store.audit(self.tenant, "merge", skill=keep, version=a.version, detail={"absorbed": absorb})
        self._router_dirty = True
        return a

    def edit_skill(self, name: str, yaml_text: str, note: str = "owner edit") -> Skill:
        """Owner edits the YAML directly. Rung and origin cannot be raised by editing."""
        old = self.store.skill(self.tenant, name)
        rep = validate(yaml_text, self.s.trust.sensitive_max_rung)
        if not rep.ok:
            raise ValueError("; ".join(rep.errors))
        new = rep.skill
        if new.skill != name:
            raise ValueError("use rename to change a skill's name")
        new.trust_rung = min(new.trust_rung, old.trust_rung)
        new.origin, new.owner = old.origin, self.tenant
        new.version = bump(old.version)
        new.changelog = old.changelog + [ChangeLogEntry(version=new.version, note=note)]
        mem = self.store.memory(self.tenant, name)
        known = {m.message for m in mem}
        mem += [MemoryItem(f"owner-example-{i}", e.in_, e.out, detect_language(e.in_))
                for i, e in enumerate(new.examples) if e.in_ not in known]
        self.store.save_skill(new, mem, self.store.head(self.tenant, name)["status"], note=note)
        self.store.audit(self.tenant, "edit", skill=name, version=new.version)
        self._router_dirty = True
        return new

    def import_marketplace(self, yaml_text: str) -> Skill:
        """A bought skill is a template: it arrives at rung 0 and must earn trust here."""
        data = yaml_text if isinstance(yaml_text, dict) else None
        sk = load_yaml(yaml_text) if data is None else Skill.model_validate(data)
        sk.owner, sk.origin, sk.trust_rung = self.tenant, "marketplace", 0
        if self.store.head(self.tenant, sk.skill):
            sk.skill = f"{sk.skill}_mkt"[:60]
            sk.trigger.intents = [sk.skill]
        rep = validate(sk.model_dump(by_alias=True))
        if not rep.ok:
            raise ValueError("; ".join(rep.errors))
        mem = [MemoryItem(f"mkt-{i}", e.in_, e.out, detect_language(e.in_)) for i, e in enumerate(sk.examples)]
        self.store.save_skill(sk, mem, "proposed", note="marketplace import")
        self.store.audit(self.tenant, "marketplace_import", skill=sk.skill, version=sk.version, rung=0)
        return sk

    def rollback(self, name: str, version: str) -> Skill:
        self.store.skill(self.tenant, name, version)  # raises if missing
        frm = self.store.head(self.tenant, name)["version"]
        self.store.set_head(self.tenant, name, version=version)
        self.executor.forget(name)
        self.store.audit(self.tenant, "rollback", skill=name, version=version, detail={"from": frm})
        self._router_dirty = True
        return self.store.skill(self.tenant, name)

    # ------------------------------------------------------------------ serving ---------------
    def _approved(self) -> dict[str, Skill]:
        return {h["name"]: self.store.skill(self.tenant, h["name"]) for h in self.store.heads(self.tenant, "approved")}

    def refresh_router(self) -> None:
        skills = self._approved()
        mems = {n: (self.store.memory(self.tenant, n) or
                    [MemoryItem(f"ex-{i}", e.in_, e.out, "") for i, e in enumerate(s.examples)])
                for n, s in skills.items()}
        self.router.fit(mems, {n: s.trigger.min_confidence for n, s in skills.items()},
                        {n: s.title for n, s in skills.items()})
        self._router_dirty = False

    def handle(self, text: str, customer: str = "customer", customer_names: list[str] | None = None,
               ts: datetime | None = None, conv_id: str = "") -> dict:
        """Process one incoming customer message. Returns what happened, for the dashboard."""
        if self._router_dirty:
            self.refresh_router()
        ts = ts or datetime.now()
        m = mask(text, customer_names)
        if customer_names and customer_names[0] and "<NAME>" not in m.vault:
            m.vault["<NAME>"] = customer_names[0]  # profile name, used only to address the reply
        msg = m.text
        route = self.router.route(msg)
        cost = route.cost_inr
        angry = is_angry(msg)
        skill = draft = None
        if route.skill:
            skill = self.store.skill(self.tenant, route.skill)
            cost += self.s.cost.small_call_inr
            draft = self.executor.draft(skill, self.store.memory(self.tenant, skill.skill), msg)
        hit_mentions = []
        if skill:
            for rule in skill.escalate_if:
                if rule.mentions:
                    hit_mentions += mentions(msg, rule.mentions)
        if angry or hit_mentions:
            action = "escalated"
        elif not skill:
            action = "unknown"
        else:
            action = RUNG_ACTION[skill.trust_rung]
            if action == "auto":
                hour_ok = self.s.auto_hours[0] <= ts.hour < self.s.auto_hours[1]
                clean = not draft.unresolved and not draft.blocked
                action = "auto_sent" if hour_ok and clean else "approve"
            elif draft.blocked or draft.unresolved:
                action = "draft" if skill.trust_rung >= 1 else "shadow"
        status = {"shadow": "shadow", "draft": "pending", "approve": "pending", "auto_sent": "auto_sent",
                  "escalated": "escalated", "unknown": "unknown"}[action]
        draft_text = draft.text if draft else ""
        if action == "unknown":
            if route.path != "unknown" or self.large is None:
                cost += self.s.cost.large_call_inr  # a suggested reply for the owner
            # else: the fallback call already made for routing returns the suggestion too
            draft_text = self._suggest(msg)
        with self.store.tx() as db:
            cur = db.execute(
                "INSERT INTO drafts (tenant, ts, conv_id, skill, version, rung, confidence, path, message, draft, "
                "status, evidence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.tenant, ts.isoformat(), conv_id, skill.skill if skill else None,
                 skill.version if skill else None, skill.trust_rung if skill else None, route.confidence,
                 route.path, msg, draft_text, status,
                 json.dumps({"nearest_conv": route.nearest_conv, "template_conv": draft.source_conv if draft else None,
                             "samples": skill.evidence.sample_conversation_ids[:3] if skill else [],
                             "candidates": route.candidates, "mentions": hit_mentions, "angry": angry,
                             "tools": draft.tools_called if draft else [],
                             "blocked": draft.blocked if draft else []})))
            draft_id = cur.lastrowid
            if action == "unknown":
                db.execute("INSERT INTO unknowns (tenant, ts, conv_id, message, suggested) VALUES (?,?,?,?,?)",
                           (self.tenant, ts.isoformat(), conv_id, msg, draft_text))
        self._vaults[draft_id] = m.vault
        sent_id = None
        if action == "auto_sent":
            check_tool(skill, "send_message", approved=True)
            sent_id = self.channel.send(customer, unmask(draft_text, m.vault))
            self._bump(skill.skill, auto=True, draft_id=draft_id)
        self.store.audit(self.tenant, "reply", conv_id=conv_id, skill=skill.skill if skill else "",
                         version=skill.version if skill else "", rung=skill.trust_rung if skill else None,
                         confidence=route.confidence, path=route.path, action=action, cost_inr=round(cost, 4),
                         ts=ts.isoformat(),
                         detail={"draft_id": draft_id, "evidence": skill.evidence.sample_conversation_ids[:3]
                                 if skill else [], "lang": detect_language(msg), "sent_id": sent_id})
        return {"draft_id": draft_id, "action": action, "skill": skill.skill if skill else None,
                "version": skill.version if skill else None, "rung": skill.trust_rung if skill else None,
                "confidence": route.confidence, "path": route.path, "draft": draft_text,
                "draft_for_owner": unmask(draft_text, m.vault), "message": msg, "cost_inr": round(cost, 4),
                "reason": ("angry" if angry else f"mentions {hit_mentions}") if action == "escalated" else ""}

    def _suggest(self, msg: str) -> str:
        if self.router.emb is None:
            return ""
        j = int((self.router.X @ self.router.emb.sparse([msg]).T).toarray().ravel().argmax())
        conv = self.router.convs[j]
        for name in set(self.router.labels):
            for it in self.store.memory(self.tenant, name):
                if it.conv_id == conv:
                    return it.template.replace("{customer_name}", "<NAME>")
        return ""

    # ------------------------------------------------------------------ owner on drafts -------
    def owner_act(self, draft_id: int, final_text: str | None = None, make_rule: bool = False,
                  customer: str = "customer") -> dict:
        """The owner sends (unchanged or edited) a pending draft, or replies themselves to a shadow,
        escalated or unknown message. Updates trust stats and records corrections."""
        row = self.store.q("SELECT * FROM drafts WHERE id=? AND tenant=?", (draft_id, self.tenant))
        if not row:
            raise KeyError(draft_id)
        d = row[0]
        if d["status"] not in ("pending", "shadow", "escalated", "unknown"):
            raise ValueError(f"draft {draft_id} is {d['status']}")
        vault = self._vaults.pop(draft_id, {})
        if final_text is None:
            final_masked = d["draft"]
        else:
            final_masked = final_text
            names = [v for k, v in vault.items() if k.startswith("<NAME")]
            for ph, val in sorted(vault.items(), key=lambda kv: -len(kv[1])):  # same placeholders as the draft
                if not ph.startswith("<NAME"):
                    final_masked = re.sub(rf"(?<!\w){re.escape(val)}(?!\w)", ph, final_masked)
            final_masked = mask(final_masked, names).text  # names, incl. first-name-only mentions
        outcome = classify_edit(d["draft"], final_masked) if d["draft"] else "major"
        status = {"pending": "sent", "shadow": "owner_replied", "escalated": "owner_replied",
                  "unknown": "owner_replied"}[d["status"]]
        if d["status"] == "shadow":
            ok = reply_match(d["draft"], final_masked)
            outcome = "would_accept" if ok else "would_reject"
        with self.store.tx() as db:
            db.execute("UPDATE drafts SET status=?, final=?, outcome=? WHERE id=?",
                       (status, final_masked, outcome, draft_id))
            if d["status"] == "unknown":
                db.execute("UPDATE unknowns SET owner_reply=? WHERE tenant=? AND message=? AND owner_reply IS NULL",
                           (final_masked, self.tenant, d["message"]))
        self.channel.send(customer, unmask(final_masked, vault))
        result = {"draft_id": draft_id, "outcome": outcome, "promotion": None, "diff": None}
        if d["skill"] and d["status"] in ("pending", "shadow"):
            ok = outcome in ("unchanged", "minor", "would_accept")
            result["promotion"] = self._bump(d["skill"], ok=ok, unchanged=outcome == "unchanged")
            if outcome in ("minor", "major", "would_reject") or make_rule:
                result["diff"] = self._record_correction(d, final_masked, explicit=make_rule)
        self.store.audit(self.tenant, "owner_action", skill=d["skill"] or "", version=d["version"] or "",
                         rung=d["rung"], action=outcome, detail={"draft_id": draft_id, "make_rule": make_rule})
        return result

    def complaint(self, draft_id: int, note: str = "") -> dict:
        d = self.store.q("SELECT * FROM drafts WHERE id=?", (draft_id,))[0]
        if not d["skill"]:
            return {"demoted": False}
        res = self._set_rung(d["skill"], max(0, self.store.head(self.tenant, d["skill"])["rung"] - 1),
                             reason=f"complaint on draft {draft_id}: {note}")
        st = self.store.stats(self.tenant, d["skill"])
        st["complaints"] += 1
        self.store.set_head(self.tenant, d["skill"], stats=st)
        return {"demoted": True, **res}

    # ------------------------------------------------------------------ trust ladder ----------
    def _bump(self, name: str, ok: bool = True, unchanged: bool = False, auto: bool = False,
              draft_id: int | None = None) -> dict | None:
        st = self.store.stats(self.tenant, name)
        if auto:
            st["auto_sent"] += 1
            st["audit_pool"].append(draft_id)
        else:
            st["n"] += 1
            st["ok"] += int(ok)
            st["unchanged"] += int(unchanged)
        self.store.set_head(self.tenant, name, stats=st)
        return self._maybe_promote(name)

    def _maybe_promote(self, name: str) -> dict | None:
        h = self.store.head(self.tenant, name)
        st, rung, g = json.loads(h["stats"]), h["rung"], self.s.trust
        sk = self.store.skill(self.tenant, name)
        cap = g.sensitive_max_rung if sk.is_sensitive else 3
        if rung >= cap:
            return None
        n = st["n"]
        if rung == 0 and n >= g.shadow_min_messages and st["ok"] / n >= g.shadow_min_acceptance:
            return self._set_rung(name, 1, f"shadow acceptance {st['ok'] / n:.0%} over {n}")
        if rung == 1 and n >= g.draft_min_messages and st["ok"] / n >= g.draft_min_ok_rate:
            return self._set_rung(name, 2, f"sent with no or minor edits {st['ok'] / n:.0%} over {n}")
        if rung == 2 and n >= g.approve_min_messages and st["unchanged"] / n >= g.approve_min_unchanged_rate \
                and st["complaints"] == 0:
            return self._set_rung(name, 3, f"approved unchanged {st['unchanged'] / n:.0%} over {n}, no complaints")
        return None

    def _set_rung(self, name: str, rung: int, reason: str) -> dict:
        h = self.store.head(self.tenant, name)
        old = h["rung"]
        st = fresh_stats()
        st["complaints"] = json.loads(h["stats"]).get("complaints", 0) if rung > old else 0
        st["rung_history"] = json.loads(h["stats"]).get("rung_history", []) + [[old, rung, reason]]
        self.store.set_head(self.tenant, name, rung=rung, stats=st)
        self.store.audit(self.tenant, "promote" if rung > old else "demote", skill=name, version=h["version"],
                         rung=rung, detail={"from": old, "reason": reason})
        return {"skill": name, "from": old, "to": rung, "reason": reason}

    def audit_sample(self, name: str) -> list[dict]:
        """At rung 3 the owner reviews a sample of auto-sent replies (weekly in the product)."""
        st = self.store.stats(self.tenant, name)
        if len(st["audit_pool"]) < self.s.trust.audit_window:
            return []
        ids = self.rng.sample(st["audit_pool"], min(self.s.trust.audit_sample, len(st["audit_pool"])))
        rows = self.store.q(f"SELECT id, message, draft FROM drafts WHERE id IN ({','.join('?' * len(ids))})",
                            tuple(ids))
        return [dict(r) for r in rows]

    def audit_review(self, name: str, verdicts: dict[int, bool]) -> dict | None:
        st = self.store.stats(self.tenant, name)
        st["audit_pool"] = []
        self.store.set_head(self.tenant, name, stats=st)
        acc = sum(verdicts.values()) / max(1, len(verdicts))
        self.store.audit(self.tenant, "audit_review", skill=name, detail={"acceptance": acc, "n": len(verdicts)})
        if acc < self.s.trust.audit_min_acceptance:
            return self._set_rung(name, 2, f"audit sample acceptance {acc:.0%}")
        return None

    # ------------------------------------------------------------------ learning --------------
    def _record_correction(self, d, final: str, explicit: bool) -> dict | None:
        sig = edit_signature(d["draft"], final)
        if not explicit and is_misroute(final, self.store.memory(self.tenant, d["skill"])):
            # The owner answered a different question: the router picked the wrong skill. Teaching
            # this skill the other answer would corrupt it, so the pair goes to the unknown pool,
            # where repeated ones become a new skill proposal.
            with self.store.tx() as db:
                db.execute("INSERT INTO unknowns (tenant, ts, conv_id, message, suggested, owner_reply) "
                           "VALUES (?,?,?,?,?,?)", (self.tenant, d["ts"], d["conv_id"], d["message"], d["draft"],
                                                    final))
            self.store.audit(self.tenant, "misroute", skill=d["skill"], version=d["version"],
                             detail={"draft_id": d["id"]})
            return None
        with self.store.tx() as db:
            db.execute("INSERT INTO corrections (tenant, skill, version, message, draft, final, signature, explicit, "
                       "ts) VALUES (?,?,?,?,?,?,?,?,?)",
                       (self.tenant, d["skill"], d["version"], d["message"], d["draft"], final, sig, int(explicit),
                        d["ts"]))
        if explicit:
            return self.propose_diff(d["skill"], sig, explicit=True)
        if sig == "style":
            return None  # wording preferences alone never become rules without "make this a rule"
        open_diff = self.store.q("SELECT id FROM diffs WHERE tenant=? AND skill=? AND status IN ('blocked', "
                                 "'needs_owner') AND kind=? ORDER BY id DESC LIMIT 1",
                                 (self.tenant, d["skill"], "fact_change:" + sig))
        if open_diff:  # an equivalent change already waits for the owner; add this as more evidence
            with self.store.tx() as db:
                db.execute("UPDATE corrections SET consumed_by=? WHERE tenant=? AND skill=? AND signature=? AND "
                           "consumed_by IS NULL", (open_diff[0]["id"], self.tenant, d["skill"], sig))
            return None
        n = self.store.q("SELECT COUNT(*) c FROM corrections WHERE tenant=? AND skill=? AND signature=? "
                         "AND consumed_by IS NULL", (self.tenant, d["skill"], sig))[0]["c"]
        if n >= self.s.learning.min_similar_corrections:
            return self.propose_diff(d["skill"], sig)
        return None

    def propose_diff(self, name: str, signature: str, explicit: bool = False, policy_change: bool = False) -> dict:
        rows = self.store.q("SELECT * FROM corrections WHERE tenant=? AND skill=? AND signature=? AND "
                            "consumed_by IS NULL ORDER BY id", (self.tenant, name, signature))
        if explicit:
            rows = rows[-1:]
        old = self.store.skill(self.tenant, name)
        mem = self.store.memory(self.tenant, name)
        new = old.model_copy(deep=True)
        new.version = bump(old.version)
        subs = []
        if signature != "style":
            sig = json.loads(signature)
            rem = [f for f in sig["removed"] if f.startswith("num:")]
            add = [f for f in sig["added"] if f.startswith("num:")]
            if len(rem) == 1 and len(add) == 1:
                subs.append((rem[0][4:], add[0][4:]))

        def apply(t: str) -> str:
            for a, b in subs:
                t = re.sub(rf"(?<!\d)(?<!\d\.){re.escape(a)}(?!\d|\.\d)", b, t)
            return t

        new_mem = [MemoryItem(m.conv_id, m.message, apply(m.template), m.lang) for m in mem]
        for r in rows:
            new_mem.append(MemoryItem(f"correction-{r['id']}", r["message"], slotify(r["message"], r["final"]),
                                      detect_language(r["message"])))
        for e in new.examples:
            e.out = apply(e.out)
        new.instructions = [apply(i) for i in new.instructions]
        if explicit and rows:
            new.examples.insert(0, Example(**{"in": rows[0]["message"],
                                                            "out": slotify(rows[0]["message"], rows[0]["final"])}))
        desc = (f"replace {', '.join(f'{a} -> {b}' for a, b in subs)}" if subs else "add corrected examples") + \
               f" (from {len(rows)} owner correction{'s' if len(rows) != 1 else ''}" + \
               (", owner said 'make this a rule')" if explicit else ")")
        new.changelog = old.changelog + [ChangeLogEntry(version=new.version, note=desc)]
        before, after, n = self.replay_skill(name, old, mem, new, new_mem)
        kind = "explicit_rule" if explicit else (("fact_change:" + signature) if subs else "examples")
        tol = self.s.learning.replay_tolerance
        reverses = None
        if subs:
            last = self.store.q("SELECT id, description FROM diffs WHERE tenant=? AND skill=? AND status IN "
                                "('shipped','overridden') ORDER BY id DESC LIMIT 1", (self.tenant, name))
            a, b = subs[0]
            if last and f"{b} -> {a}" in last[0]["description"]:
                reverses = last[0]["id"]
                desc += f"; reverses diff {reverses}"
        if n < self.s.learning.min_replay_chats or reverses:
            status = "needs_owner"
        elif after >= before - tol:
            status = "shipped"
        elif policy_change:
            status = "overridden"
        else:
            status = "blocked"
        with self.store.tx() as db:
            cur = db.execute("INSERT INTO diffs (tenant, skill, from_version, to_version, kind, description, "
                             "replay_before, replay_after, replay_n, status, candidate_yaml, candidate_memory, ts) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (self.tenant, name, old.version, new.version, kind, desc, before, after, n, status,
                              new.to_yaml(), json.dumps([asdict(m) for m in new_mem], ensure_ascii=False),
                              datetime.now().isoformat(timespec="seconds")))
            diff_id = cur.lastrowid
            db.executemany("UPDATE corrections SET consumed_by=? WHERE id=?", [(diff_id, r["id"]) for r in rows])
        if status in ("shipped", "overridden"):
            self._ship(diff_id, stale_facts=[a for a, _ in subs] if status == "overridden" else [])
        self.store.audit(self.tenant, "diff", skill=name, version=new.version, action=status,
                         detail={"diff_id": diff_id, "description": desc, "replay_before": before,
                                 "replay_after": after, "replay_n": n})
        return {"diff_id": diff_id, "skill": name, "status": status, "description": desc,
                "replay_before": before, "replay_after": after, "replay_n": n}

    def override_diff(self, diff_id: int) -> dict:
        """Owner confirms a blocked diff is a deliberate policy change (e.g. a new price).
        It ships, and frozen replay chats that state the old fact are marked stale."""
        d = self.store.q("SELECT * FROM diffs WHERE id=? AND tenant=?", (diff_id, self.tenant))[0]
        if d["status"] not in ("blocked", "needs_owner"):
            raise ValueError(f"diff {diff_id} is {d['status']}")
        m = re.findall(r"(\d+) -> (\d+)", d["description"])
        self._ship(diff_id, stale_facts=[a for a, _ in m])
        with self.store.tx() as db:
            db.execute("UPDATE diffs SET status='overridden' WHERE id=?", (diff_id,))
        self.store.audit(self.tenant, "diff_override", skill=d["skill"], version=d["to_version"],
                         detail={"diff_id": diff_id})
        return {"diff_id": diff_id, "status": "overridden"}

    def _ship(self, diff_id: int, stale_facts: list[str]) -> None:
        d = self.store.q("SELECT * FROM diffs WHERE id=?", (diff_id,))[0]
        sk = load_yaml(d["candidate_yaml"])
        h = self.store.head(self.tenant, d["skill"])
        sk.trust_rung = h["rung"]
        mem = [MemoryItem(**x) for x in json.loads(d["candidate_memory"])]
        self.store.save_skill(sk, mem, h["status"], note=d["description"])
        if stale_facts:
            if self._router_dirty:
                self.refresh_router()
            for r in self.store.frozen(self.tenant):
                if self.router.route(r["message"]).skill != d["skill"]:
                    continue
                f = facts(r["reply"])
                if any(f"num:{x}" in f for x in stale_facts):
                    with self.store.tx() as db:
                        db.execute("UPDATE history SET stale=1 WHERE tenant=? AND conv_id=?",
                                   (self.tenant, r["conv_id"]))
        self.executor.forget(d["skill"])
        self._router_dirty = True

    # ------------------------------------------------------------------ replay ----------------
    def replay_skill(self, name: str, old: Skill, old_mem: list[MemoryItem], new: Skill,
                     new_mem: list[MemoryItem]) -> tuple[float, float, int]:
        """Replay frozen past chats that route to this skill with the old and the new version."""
        if self._router_dirty:
            self.refresh_router()
        ex = Executor()
        hits_old = hits_new = n = 0
        for r in self.store.frozen(self.tenant):
            if is_angry(r["message"]):
                continue
            route = self.router.route(r["message"])
            if route.skill != name:
                continue
            n += 1
            hits_old += reply_match(ex.draft(old, old_mem, r["message"]).text, r["reply"])
            hits_new += reply_match(ex.draft(new, new_mem, r["message"]).text, r["reply"])
        if n == 0:
            return 0.0, 0.0, 0
        return round(hits_old / n, 4), round(hits_new / n, 4), n

    def replay_all(self) -> dict:
        """Score the current approved skill set on the frozen replay chats (never mined)."""
        if self._router_dirty:
            self.refresh_router()
        rows = self.store.frozen(self.tenant)
        answered = matched = escalated = unknown = small = 0
        per_skill = defaultdict(lambda: [0, 0])
        for r in rows:
            route = self.router.route(r["message"])
            if is_angry(r["message"]):
                escalated += 1
                continue
            if not route.skill:
                unknown += 1
                continue
            sk = self.store.skill(self.tenant, route.skill)
            if any(rule.mentions and mentions(r["message"], rule.mentions) for rule in sk.escalate_if):
                escalated += 1
                continue
            answered += 1
            small += route.path == "small"
            dr = self.executor.draft(sk, self.store.memory(self.tenant, sk.skill), r["message"])
            ok = reply_match(dr.text, r["reply"])
            matched += ok
            per_skill[route.skill][0] += ok
            per_skill[route.skill][1] += 1
        total = len(rows)
        return {"frozen_chats": total, "answered": answered, "escalated": escalated, "unknown": unknown,
                "answered_share": round(answered / max(1, total), 4),
                "accuracy_on_answered": round(matched / max(1, answered), 4),
                "small_path_share": round(small / max(1, answered), 4),
                "per_skill": {k: {"n": v[1], "accuracy": round(v[0] / v[1], 3)} for k, v in sorted(per_skill.items())}}

    # ------------------------------------------------------------------ unknowns --------------
    def mine_unknowns(self, min_cluster_size: int = 8) -> list[Skill]:
        rows = self.store.q("SELECT * FROM unknowns WHERE tenant=? AND owner_reply IS NOT NULL AND mined=0",
                            (self.tenant,))
        if len(rows) < min_cluster_size * 2:
            return []
        threads = [Thread(f"unknown-{r['id']}", "", _msgs({"message": r["message"], "reply": r["owner_reply"],
                                                            "ts": r["ts"]})) for r in rows]
        cfg = self.s.miner.__class__(**{**self.s.miner.__dict__, "min_cluster_size": min_cluster_size,
                                        "min_samples": 3})
        res = mine(threads, self.tenant, cfg)
        out = []
        existing = {h["name"] for h in self.store.heads(self.tenant)}
        used = set()
        for p in res.proposals:
            if p.skill.skill in existing:
                p.skill.skill = f"{p.skill.skill}_new"[:60]
                p.skill.trigger.intents = [p.skill.skill]
            p.skill.changelog = [ChangeLogEntry(version="0.1.0", note=f"proposed from {len(p.memory)} unmatched messages")]
            self.store.save_skill(p.skill, p.memory, "proposed", note="from unknowns")
            used |= {int(i.split("-")[1]) for i in p.member_ids}
            out.append(p.skill)
        if used:
            with self.store.tx() as db:
                db.executemany("UPDATE unknowns SET mined=1 WHERE id=?", [(i,) for i in used])
        self.store.audit(self.tenant, "mine_unknowns", detail={"unknowns": len(rows), "proposals": len(out)})
        return out

    # ------------------------------------------------------------------ reporting -------------
    def skill_report(self, minutes_per_reply: float = 2.0) -> dict:
        """The free 'Skill Report' hook: top repeated questions and the hours they cost."""
        heads = self.store.heads(self.tenant)
        rows = []
        for h in heads:
            if h["status"] in ("rejected", "merged"):
                continue
            sk = self.store.skill(self.tenant, h["name"])
            rows.append({"skill": sk.skill, "title": sk.title, "status": h["status"], "rung": h["rung"],
                         "chats": sk.evidence.learned_from, "coverage": sk.evidence.coverage,
                         "hours": round(sk.evidence.learned_from * minutes_per_reply / 60, 1),
                         "sensitive": sk.is_sensitive, "example": sk.examples[0].in_})
        rows.sort(key=lambda r: -r["chats"])
        hist = self.store.q("SELECT MIN(ts) a, MAX(ts) b, COUNT(*) n FROM history WHERE tenant=?", (self.tenant,))[0]
        return {"tenant": self.tenant, "history_chats": hist["n"], "from": hist["a"], "to": hist["b"],
                "assumed_minutes_per_reply": minutes_per_reply, "top_questions": rows[:20],
                "covered_share": round(sum(r["coverage"] for r in rows), 3)}

    def metrics(self) -> dict:
        rows = self.store.q("SELECT action, path, cost_inr FROM audit WHERE tenant=? AND kind='reply'",
                            (self.tenant,))
        n = len(rows)
        acts = Counter(r["action"] for r in rows)
        paths = Counter(r["path"] for r in rows)
        cost = sum(r["cost_inr"] for r in rows)
        return {"messages": n, "actions": dict(acts), "paths": dict(paths),
                "large_model_share": round(paths.get("large", 0) / max(1, n), 4),
                "large_or_unknown_share": round((paths.get("large", 0) + paths.get("unknown", 0)) / max(1, n), 4),
                "model_cost_inr_total": round(cost, 2), "model_cost_inr_per_chat": round(cost / max(1, n), 4)}


def _msgs(r) -> list:
    from .channels import Message

    ts = datetime.fromisoformat(r["ts"]) if r["ts"] else datetime.now()
    return [Message("customer", "customer", r["message"], ts), Message("business", "business", r["reply"], ts)]
