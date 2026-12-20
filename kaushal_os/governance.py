"""Roles, sign-in, approval chains for trust-ladder promotions, and actor-stamped audit.

Shared by the owner phone view and the enterprise console; both run on the same API.

- A tenant with no users is a single-owner shop ("sme" mode): no sign-in in this prototype, every
  call acts as the owner, and only the step to rung 3 (auto-send) waits for the owner's tap.
- A tenant with users is part of an organisation ("enterprise" mode): every API call needs a
  session token, the user's role must allow the action, and each promotion up the trust ladder
  goes through a multi-step approval chain (for example reviewer, then compliance).
- Company sign-in (SSO) is a STUB: it issues a local token for a seeded user by email. No SAML or
  OIDC provider is called.
"""
from __future__ import annotations

import contextvars
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from .engine import Engine
from .store import Store, now

ROLES = ("owner", "reviewer", "compliance", "admin")
ROLE_LABELS = {
    "owner": "Business owner: everything, and the last say on auto-send",
    "reviewer": "Reviews drafts, manages skills, first approval on promotions",
    "compliance": "Approves promotions, demotes and rolls back skills, exports the audit log",
    "admin": "Manages users, approval policy and data imports; cannot send replies",
}

PERMISSIONS: dict[str, set[str]] = {
    "view": {"owner", "reviewer", "compliance", "admin"},
    "reply": {"owner", "reviewer"},
    "message": {"owner", "reviewer", "admin"},
    "skills": {"owner", "reviewer"},
    "policy_change": {"owner"},
    "demote": {"owner", "compliance"},
    "rollback": {"owner", "compliance"},
    "data": {"owner", "admin"},
    "replay": {"owner", "reviewer", "compliance", "admin"},
    "audit_export": {"owner", "compliance", "admin"},
    "users_view": {"owner", "compliance", "admin"},
    "users": {"owner", "admin"},
    "governance": {"owner", "admin"},
    "promotion_decide": {"owner", "reviewer", "compliance"},
}
PERMISSION_LABELS = {
    "view": "See skills, queue, reports and the audit log",
    "reply": "Send or edit replies, report a complaint",
    "message": "Feed a test customer message",
    "skills": "Approve, reject, edit, rename and merge skills",
    "policy_change": "Confirm a blocked change as a new business policy",
    "demote": "Move a skill down the trust ladder",
    "rollback": "Roll a skill back to an earlier version",
    "data": "Import chat history and mine new skills",
    "replay": "Run regression replay",
    "audit_export": "Export the audit log as CSV",
    "users_view": "See users and roles",
    "users": "Add users and change roles",
    "governance": "Change the approval chains",
    "promotion_decide": "Approve a promotion step that needs their role",
}

SME_CHAINS = {"3": ["owner"]}
ENTERPRISE_CHAINS = {"1": ["reviewer"], "2": ["reviewer", "compliance"], "3": ["reviewer", "compliance", "owner"]}
REJECT_COOLDOWN = 50  # owner decisions on a skill before a rejected promotion is asked for again
SESSION_HOURS = 12

GOV_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, email TEXT UNIQUE, name TEXT, role TEXT, tenants TEXT, active INTEGER DEFAULT 1,
  created_at TEXT);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id TEXT, created_at TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS policies (tenant TEXT PRIMARY KEY, policy TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS promotions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, skill TEXT, version TEXT, from_rung INTEGER,
  to_rung INTEGER, reason TEXT, evidence TEXT, steps TEXT, status TEXT, n_at_request INTEGER,
  created_at TEXT, closed_at TEXT, close_note TEXT);
CREATE INDEX IF NOT EXISTS promotions_tenant ON promotions(tenant, status);
"""

_actor: contextvars.ContextVar = contextvars.ContextVar("kaushal_actor", default=None)


class AuthRequired(Exception):
    """401: no valid session."""


class Forbidden(Exception):
    """403: signed in, but the role or tenant does not allow this."""


@dataclass
class Actor:
    id: str
    name: str
    role: str
    email: str = ""
    signed_in: bool = True
    simulated: bool = False

    def as_detail(self) -> dict:
        d = {"id": self.id, "name": self.name, "role": self.role}
        if self.simulated:
            d["simulated"] = True
        return d


LOCAL_OWNER = Actor("local-owner", "Owner (no sign-in)", "owner", signed_in=False)


class acting:
    """Stamp every audit row written inside this block with the actor."""

    def __init__(self, actor: Actor | None):
        self.actor = actor

    def __enter__(self):
        self.tok = _actor.set(self.actor)
        return self.actor

    def __exit__(self, *exc):
        _actor.reset(self.tok)


def current_actor() -> Actor | None:
    return _actor.get()


class GovStore(Store):
    """Store plus users, sessions, policies and promotion requests. Audit rows carry the actor."""

    def __init__(self, path: str = ":memory:"):
        super().__init__(path)
        with self.tx() as db:
            db.executescript(GOV_SCHEMA)

    def audit(self, tenant: str, kind: str, **kw) -> int:
        a = _actor.get()
        if a is not None:
            detail = dict(kw.get("detail") or {})
            detail.setdefault("actor", a.as_detail())
            kw["detail"] = detail
        return super().audit(tenant, kind, **kw)


def _user(row) -> dict:
    return {"id": row["id"], "email": row["email"], "name": row["name"], "role": row["role"],
            "tenants": json.loads(row["tenants"] or "[]"), "active": bool(row["active"]),
            "created_at": row["created_at"]}


def _req(row) -> dict:
    return {**{k: row[k] for k in ("id", "tenant", "skill", "version", "from_rung", "to_rung", "reason", "status",
                                     "n_at_request", "created_at", "closed_at", "close_note")},
            "evidence": json.loads(row["evidence"] or "{}"), "steps": json.loads(row["steps"] or "[]")}


class Governance:
    def __init__(self, store: GovStore):
        self.store = store

    # ------------------------------------------------------------------ tenants & policy -----
    def _policy_row(self, tenant: str) -> dict | None:
        r = self.store.q("SELECT policy FROM policies WHERE tenant=?", (tenant,))
        return json.loads(r[0]["policy"]) if r else None

    def is_enterprise(self, tenant: str) -> bool:
        p = self._policy_row(tenant)
        return bool(p and p.get("mode") == "enterprise")

    def enterprise_tenants(self) -> list[str]:
        return sorted(r["tenant"] for r in self.store.q("SELECT tenant, policy FROM policies")
                      if json.loads(r["policy"]).get("mode") == "enterprise")

    def register_enterprise(self, tenant: str) -> None:
        p = self._policy_row(tenant)
        if p and p.get("mode") == "enterprise":
            return
        chains = dict(ENTERPRISE_CHAINS)
        self._write_policy(tenant, {"mode": "enterprise", "chains": chains})
        self.store.audit(tenant, "org_registered", detail={"chains": chains})

    def policy(self, tenant: str) -> dict:
        p = self._policy_row(tenant)
        if p:
            return p
        return {"mode": "sme", "chains": dict(SME_CHAINS)}

    def _write_policy(self, tenant: str, policy: dict) -> None:
        with self.store.tx() as db:
            db.execute("INSERT OR REPLACE INTO policies VALUES (?,?,?)", (tenant, json.dumps(policy), now()))

    def set_chains(self, tenant: str, chains: dict) -> dict:
        clean = {}
        for k, roles in (chains or {}).items():
            if str(k) not in ("1", "2", "3"):
                raise ValueError(f"rung {k} is not 1, 2 or 3")
            if not isinstance(roles, list) or any(r not in ROLES for r in roles):
                raise ValueError(f"rung {k}: roles must be from {list(ROLES)}")
            if len(set(roles)) != len(roles):
                raise ValueError(f"rung {k}: a role may appear once per chain")
            if roles:
                clean[str(k)] = roles
        p = self.policy(tenant)
        if p["mode"] == "enterprise" and "3" not in clean:
            raise ValueError("an organisation must keep an approval chain for auto-send (rung 3)")
        before = p.get("chains", {})
        p = {**p, "chains": clean}
        self._write_policy(tenant, p)
        self.store.audit(tenant, "policy_change", detail={"before": before, "after": clean})
        return p

    def chain_for(self, tenant: str, rung: int) -> list[str]:
        return list(self.policy(tenant).get("chains", {}).get(str(rung), []))

    # ------------------------------------------------------------------ users ----------------
    def users(self, tenant: str | None = None) -> list[dict]:
        rows = [_user(r) for r in self.store.q("SELECT * FROM users ORDER BY created_at, email")]
        if tenant is None:
            return rows
        return [u for u in rows if tenant in u["tenants"] or "*" in u["tenants"]]

    def any_users(self) -> bool:
        return bool(self.store.q("SELECT 1 FROM users LIMIT 1"))

    def user(self, user_id: str) -> dict:
        r = self.store.q("SELECT * FROM users WHERE id=?", (user_id,))
        if not r:
            raise KeyError(user_id)
        return _user(r[0])

    def add_user(self, email: str, name: str, role: str, tenants: list[str], by: Actor | None = None) -> dict:
        email = (email or "").strip().lower()
        if "@" not in email:
            raise ValueError("a work email is needed")
        if role not in ROLES:
            raise ValueError(f"role must be one of {list(ROLES)}")
        if by and by.role != "owner" and role == "owner":
            raise Forbidden("only an owner can add another owner")
        existing = self.store.q("SELECT * FROM users WHERE email=?", (email,))
        if existing:
            u = _user(existing[0])
            if u["role"] != role:
                raise ValueError(f"{email} already exists as {u['role']}; change their role instead")
            new_t = sorted(set(u["tenants"]) | set(tenants))
            with self.store.tx() as db:
                db.execute("UPDATE users SET tenants=? WHERE id=?", (json.dumps(new_t), u["id"]))
            uid = u["id"]
        else:
            uid = "u_" + secrets.token_hex(4)
            with self.store.tx() as db:
                db.execute("INSERT INTO users (id, email, name, role, tenants, active, created_at) VALUES "
                           "(?,?,?,?,?,1,?)", (uid, email, name.strip() or email, role, json.dumps(tenants), now()))
        for t in tenants:
            if t != "*":
                self.register_enterprise(t)
                self.store.audit(t, "user_added", detail={"user": uid, "email": email, "role": role})
        return self.user(uid)

    def update_user(self, tenant: str, user_id: str, by: Actor, role: str | None = None,
                    active: bool | None = None) -> dict:
        u = self.user(user_id)
        if tenant not in u["tenants"] and "*" not in u["tenants"]:
            raise KeyError(user_id)
        if by.id == user_id:
            raise Forbidden("you cannot change your own role or access")
        if by.role != "owner" and (u["role"] == "owner" or role == "owner"):
            raise Forbidden("only an owner can change an owner, or make someone an owner")
        if role is not None and role not in ROLES:
            raise ValueError(f"role must be one of {list(ROLES)}")
        with self.store.tx() as db:
            if role is not None:
                db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
            if active is not None:
                db.execute("UPDATE users SET active=? WHERE id=?", (int(active), user_id))
            if active is False or role is not None:
                db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))  # sign them out
        self.store.audit(tenant, "user_changed", detail={"user": user_id, "email": u["email"],
                                                         "role": [u["role"], role or u["role"]],
                                                         "active": active if active is not None else u["active"]})
        return self.user(user_id)

    def tenants_for(self, user: dict) -> list[str]:
        if "*" in user["tenants"]:
            return self.enterprise_tenants()
        return sorted(user["tenants"])

    # ------------------------------------------------------------------ sessions -------------
    def sso_stub_login(self, email: str) -> dict:
        """STUB for the company SSO callback. A real build would verify a SAML assertion or an OIDC
        ID token from the customer's identity provider here."""
        r = self.store.q("SELECT * FROM users WHERE email=? AND active=1", ((email or "").strip().lower(),))
        if not r:
            raise AuthRequired("no active user with that email")
        u = _user(r[0])
        token = secrets.token_urlsafe(24)
        exp = (datetime.now() + timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
        with self.store.tx() as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", (token, u["id"], now(), exp))
        actor = Actor(u["id"], u["name"], u["role"], u["email"])
        with acting(actor):
            for t in self.tenants_for(u):
                self.store.audit(t, "login", detail={"method": "sso_stub"})
        return {"token": token, "expires_at": exp, "user": u}

    def logout(self, token: str) -> None:
        with self.store.tx() as db:
            db.execute("DELETE FROM sessions WHERE token=?", (token,))

    def session(self, token: str | None) -> tuple[Actor, dict] | None:
        if not token:
            return None
        r = self.store.q("SELECT s.expires_at, u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                         "WHERE s.token=?", (token,))
        if not r or not r[0]["active"] or r[0]["expires_at"] < now():
            return None
        u = _user(r[0])
        return Actor(u["id"], u["name"], u["role"], u["email"]), u

    def authorize(self, tenant: str, perm: str, token: str | None) -> Actor:
        if not self.is_enterprise(tenant):
            return LOCAL_OWNER
        s = self.session(token)
        if not s:
            raise AuthRequired("sign in needed")
        actor, user = s
        if tenant not in self.tenants_for(user):
            self._denied(tenant, actor, perm, "no access to this branch")
            raise Forbidden("you have no access to this branch")
        if actor.role not in PERMISSIONS[perm]:
            self._denied(tenant, actor, perm, "role")
            raise Forbidden(f"the {actor.role} role cannot: {PERMISSION_LABELS[perm].lower()}")
        return actor

    def _denied(self, tenant: str, actor: Actor, perm: str, why: str) -> None:
        self.store.audit(tenant, "access_denied", action=perm,
                         detail={"actor": actor.as_detail(), "permission": perm, "why": why})

    def permissions(self, role: str) -> list[str]:
        return sorted(p for p, roles in PERMISSIONS.items() if role in roles)

    # ------------------------------------------------------------------ promotions -----------
    def requests(self, tenant: str, status: str | None = None, skill: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM promotions WHERE tenant=?", [tenant]
        if status:
            sql, args = sql + " AND status=?", args + [status]
        if skill:
            sql, args = sql + " AND skill=?", args + [skill]
        return [_req(r) for r in self.store.q(sql + " ORDER BY id DESC", tuple(args))]

    def request(self, tenant: str, req_id: int) -> dict:
        r = self.store.q("SELECT * FROM promotions WHERE tenant=? AND id=?", (tenant, req_id))
        if not r:
            raise KeyError(f"promotion {req_id}")
        return _req(r[0])

    def open_request(self, engine: "GovernedEngine", name: str, old: int, rung: int, reason: str,
                     chain: list[str]) -> dict | None:
        t = engine.tenant
        if self.store.q("SELECT 1 FROM promotions WHERE tenant=? AND skill=? AND status='pending'", (t, name)):
            return None  # already waiting for people; more evidence keeps accumulating
        st = self.store.stats(t, name)
        last = self.store.q("SELECT n_at_request FROM promotions WHERE tenant=? AND skill=? AND to_rung=? AND "
                            "status='rejected' ORDER BY id DESC LIMIT 1", (t, name, rung))
        if last and st["n"] < last[0]["n_at_request"] + REJECT_COOLDOWN:
            return None
        sk = self.store.skill(t, name)
        mem = self.store.memory(t, name)
        _, acc, chats = engine.replay_skill(name, sk, mem, sk, mem)
        n = max(1, st["n"])
        evidence = {"decisions": st["n"], "ok_rate": round(st["ok"] / n, 3),
                    "unchanged_rate": round(st["unchanged"] / n, 3), "complaints": st.get("complaints", 0),
                    "replay_accuracy": acc, "replay_chats": chats, "sensitive": sk.is_sensitive,
                    "version": sk.version}
        steps = [{"role": r, "status": "waiting"} for r in chain]
        with self.store.tx() as db:
            cur = db.execute("INSERT INTO promotions (tenant, skill, version, from_rung, to_rung, reason, evidence, "
                             "steps, status, n_at_request, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (t, name, sk.version, old, rung, reason, json.dumps(evidence), json.dumps(steps),
                              "pending", st["n"], now()))
            rid = cur.lastrowid
        self.store.audit(t, "promotion_requested", skill=name, version=sk.version, rung=old,
                         detail={"request": rid, "from": old, "to": rung, "reason": reason, "chain": chain})
        return {"skill": name, "from": old, "to": rung, "reason": reason, "pending_request": rid, "chain": chain}

    def close_open(self, tenant: str, name: str, status: str, note: str) -> None:
        rows = self.store.q("SELECT id FROM promotions WHERE tenant=? AND skill=? AND status='pending'", (tenant, name))
        for r in rows:
            with self.store.tx() as db:
                db.execute("UPDATE promotions SET status=?, closed_at=?, close_note=? WHERE id=?",
                           (status, now(), note, r["id"]))
            self.store.audit(tenant, "promotion_" + status, skill=name, detail={"request": r["id"], "note": note})

    def decide(self, engine: "GovernedEngine", req_id: int, actor: Actor, approve: bool, note: str = "") -> dict:
        t = engine.tenant
        req = self.request(t, req_id)
        if req["status"] != "pending":
            raise ValueError(f"request {req_id} is {req['status']}")
        steps = req["steps"]
        i = next(k for k, s in enumerate(steps) if s["status"] == "waiting")
        need = steps[i]["role"]
        if actor.role != need:
            self._denied(t, actor, "promotion_decide", f"step needs {need}")
            raise Forbidden(f"this step needs the {need} role")
        if any(s.get("by") == actor.id for s in steps[:i]) and actor.id != LOCAL_OWNER.id:
            self._denied(t, actor, "promotion_decide", "same person on two steps")
            raise Forbidden("one person cannot approve two steps of the same request")
        steps[i] = {**steps[i], "status": "approved" if approve else "rejected", "by": actor.id,
                    "by_name": actor.name, "at": now(), "note": note}
        status, close_note = "pending", None
        if not approve:
            status, close_note = "rejected", f"rejected by {actor.role}"
        elif i == len(steps) - 1:
            head = self.store.head(t, req["skill"])
            sk = self.store.skill(t, req["skill"])
            cap = engine.s.trust.sensitive_max_rung if sk.is_sensitive else 3
            if not head or head["rung"] != req["from_rung"]:
                status, close_note = "stale", "the skill's level changed while the request waited"
            elif req["to_rung"] > cap:
                status, close_note = "stale", f"sensitive skills stop at level {cap}"
            elif head["status"] != "approved":
                status, close_note = "stale", "the skill is no longer approved"
            else:
                status, close_note = "approved", "all steps approved"
        with self.store.tx() as db:
            db.execute("UPDATE promotions SET steps=?, status=?, closed_at=?, close_note=? WHERE id=?",
                       (json.dumps(steps), status, now() if status != "pending" else None, close_note, req_id))
        kind = {"pending": "promotion_step_approved", "approved": "promotion_approved",
                "rejected": "promotion_rejected", "stale": "promotion_stale"}[status]
        self.store.audit(t, kind, skill=req["skill"], version=req["version"], rung=req["from_rung"],
                         detail={"request": req_id, "step": i + 1, "of": len(steps), "role": need, "note": note,
                                 "actor": actor.as_detail()})
        if status == "approved":
            chain = ", ".join(f"{s['role']} {s['by_name']}" for s in steps)
            engine.apply_promotion(req["skill"], req["to_rung"], f"{req['reason']}; approved by {chain}")
        return self.request(t, req_id)


class GovernedEngine(Engine):
    """The engine, with promotions routed through the tenant's approval chain. Demotions
    (complaints, failed audits, a compliance decision) always apply at once."""

    def __init__(self, *a, governance: Governance, **k):
        super().__init__(*a, **k)
        self.gov = governance

    def _set_rung(self, name: str, rung: int, reason: str) -> dict:
        old = self.store.head(self.tenant, name)["rung"]
        if rung > old:
            chain = self.gov.chain_for(self.tenant, rung)
            if chain:
                return self.gov.open_request(self, name, old, rung, reason, chain)
        res = super()._set_rung(name, rung, reason)
        if rung < old:
            self.gov.close_open(self.tenant, name, "stale", f"demoted to level {rung}")
        return res

    def apply_promotion(self, name: str, rung: int, reason: str) -> dict:
        return Engine._set_rung(self, name, rung, reason)

    def demote(self, name: str, to: int, reason: str) -> dict:
        h = self.store.head(self.tenant, name)
        if not h:
            raise KeyError(name)
        if not 0 <= to < h["rung"]:
            raise ValueError(f"level must be below the current level {h['rung']}")
        return self._set_rung(name, to, reason or "moved down by a person")
