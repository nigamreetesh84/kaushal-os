"""FastAPI service behind both views. Prototype: single process, SQLite.

Run:  python -m kaushal_os serve   (then open http://127.0.0.1:8000)

  /owner     owner phone view (single shop, no sign-in in this prototype)
  /console   enterprise console (roles, approval chains, audit export; company sign-in is stubbed)
  /classic   the original one-page dashboard

Access control is enforced here, in the API, for every tenant endpoint (see governance.py):
a tenant with users requires a session token and a role that allows the action.
"""
from __future__ import annotations

import csv
import io
import json
import os
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .channels import parse_whatsapp_export, threads_from_jsonl
from .config import Settings
from .governance import (PERMISSION_LABELS, PERMISSIONS, ROLE_LABELS, ROLES, Actor, AuthRequired, Forbidden,
                         GovernedEngine, Governance, GovStore, acting)
from .llm import large_model_from_env
from .pii import unmask
from .skill_spec import json_schema, validate

WEB = Path(__file__).parent / "web"
RUNG_NAMES = ["Shadow", "Draft", "Approve-to-send", "Auto within limits"]


class MessageIn(BaseModel):
    text: str
    customer: str = "customer"
    customer_name: str | None = None


class SendIn(BaseModel):
    final_text: str | None = None
    make_rule: bool = False


class YamlIn(BaseModel):
    yaml: str


class NameIn(BaseModel):
    name: str


class VersionIn(BaseModel):
    version: str


class SeedIn(BaseModel):
    vertical: str = "d2c"
    conversations: int = 1500
    seed: int = 7


class DecideIn(BaseModel):
    note: str = ""


class DemoteIn(BaseModel):
    to: int
    reason: str = ""


class AuditReviewIn(BaseModel):
    verdicts: dict[int, bool]


class ChainsIn(BaseModel):
    chains: dict[str, list[str]]


class UserIn(BaseModel):
    email: str
    name: str = ""
    role: str


class UserPatch(BaseModel):
    role: str | None = None
    active: bool | None = None


class LoginIn(BaseModel):
    email: str


def _token(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def next_gate(rung: int, st: dict, sensitive: bool, g) -> dict:
    """What a skill still has to show to earn the next level (the engine's own gates)."""
    cap = g.sensitive_max_rung if sensitive else 3
    if rung >= cap:
        return {"capped": True, "cap": cap, "why": "sensitive" if sensitive and cap < 3 else "top"}
    n = st.get("n", 0)
    need, key, rate_need, measure = {
        0: (g.shadow_min_messages, "ok", g.shadow_min_acceptance, "practice answers matched the owner's"),
        1: (g.draft_min_messages, "ok", g.draft_min_ok_rate, "drafts sent with no or small edits"),
        2: (g.approve_min_messages, "unchanged", g.approve_min_unchanged_rate, "sent without any change"),
    }[rung]
    return {"capped": False, "to": rung + 1, "have": n, "need": need, "rate": round(st.get(key, 0) / n, 3) if n else 0,
            "rate_needed": rate_need, "measure": measure, "complaints": st.get("complaints", 0)}


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(title="Kaushal OS (prototype)", version="0.2.0")
    store = GovStore(db_path or os.environ.get("KAUSHAL_DB", "kaushal.db"))
    gov = Governance(store)
    engines: dict[str, GovernedEngine] = {}
    settings = Settings()
    dev_sso = os.environ.get("KAUSHAL_DEV_SSO", "1") != "0"
    app.state.store, app.state.gov, app.state.settings = store, gov, settings

    def eng(tenant: str) -> GovernedEngine:
        if tenant not in engines:
            engines[tenant] = GovernedEngine(tenant, store, settings, large=large_model_from_env(), governance=gov)
        return engines[tenant]

    app.state.eng = eng

    @app.exception_handler(AuthRequired)
    async def _auth(_: Request, e: AuthRequired):
        return JSONResponse({"detail": str(e) or "sign in needed"}, status_code=401)

    @app.exception_handler(Forbidden)
    async def _forbidden(_: Request, e: Forbidden):
        return JSONResponse({"detail": str(e)}, status_code=403)

    def need(perm: str):
        def dep(tenant: str, authorization: str | None = Header(None)) -> Actor:
            return gov.authorize(tenant, perm, _token(authorization))
        return Depends(dep)

    def run(actor: Actor, fn, *a, **k):
        """Call into the engine with the actor stamped on audit rows; map errors to HTTP codes."""
        with acting(actor):
            try:
                return fn(*a, **k)
            except KeyError as e:
                raise HTTPException(404, f"not found: {e}") from e
            except ValueError as e:
                raise HTTPException(400, str(e)) from e

    # ------------------------------------------------------------------ pages ----------------
    @app.get("/")
    def home():
        return FileResponse(WEB / "home.html")

    @app.get("/owner")
    def owner_page():
        return FileResponse(WEB / "owner.html")

    @app.get("/console")
    def console_page():
        return FileResponse(WEB / "console.html")

    @app.get("/classic")
    def classic_page():
        return FileResponse(WEB / "index.html")

    # ------------------------------------------------------------------ open endpoints -------
    @app.get("/api/schema")
    def schema():
        return json_schema()

    @app.post("/api/validate")
    def validate_yaml(body: YamlIn):
        rep = validate(body.yaml)
        return {"ok": rep.ok, "errors": rep.errors, "warnings": rep.warnings}

    @app.get("/api/tenants")
    def tenants(authorization: str | None = Header(None)):
        """Shops that need no sign-in, plus the branches the signed-in user can open."""
        known = {r["tenant"] for r in store.q("SELECT DISTINCT tenant FROM heads")} | set(engines)
        out = {t for t in known if not gov.is_enterprise(t)}
        s = gov.session(_token(authorization))
        if s:
            out |= set(gov.tenants_for(s[1]))
        return sorted(out)

    @app.get("/api/roles")
    def roles():
        return {"roles": [{"role": r, "label": ROLE_LABELS[r]} for r in ROLES],
                "permissions": [{"permission": p, "label": PERMISSION_LABELS[p], "roles": sorted(PERMISSIONS[p])}
                                for p in PERMISSIONS],
                "rungs": RUNG_NAMES}

    # ------------------------------------------------------------------ sign-in (stub) -------
    @app.get("/api/auth/sso")
    def sso_info():
        info = {"stubbed": True, "provider": None,
                "note": "Company sign-in (SAML / OIDC) is not built. This prototype issues a local session "
                        "for a seeded user by email.",
                "dev_login": dev_sso, "org_exists": gov.any_users()}
        if dev_sso:
            info["dev_users"] = [{"email": u["email"], "name": u["name"], "role": u["role"]}
                                 for u in gov.users() if u["active"]]
        return info

    @app.post("/api/auth/sso/stub-login")
    def sso_login(body: LoginIn):
        if not dev_sso:
            raise HTTPException(501, "company sign-in is not configured")
        return gov.sso_stub_login(body.email)

    @app.post("/api/auth/logout")
    def logout(authorization: str | None = Header(None)):
        tok = _token(authorization)
        if tok:
            gov.logout(tok)
        return {"ok": True}

    @app.get("/api/me")
    def me(authorization: str | None = Header(None)):
        s = gov.session(_token(authorization))
        if not s:
            raise AuthRequired("sign in needed")
        actor, user = s
        return {"user": user, "permissions": gov.permissions(actor.role), "tenants": gov.tenants_for(user)}

    @app.post("/api/console/demo-setup")
    def demo_setup():
        """Builds the synthetic NBFC organisation (two branches, five users). Only on an empty user table."""
        if gov.any_users():
            raise HTTPException(409, "an organisation already exists in this database")
        from .console_demo import build

        return build(gov, eng)

    # ------------------------------------------------------------------ data -----------------
    @app.post("/api/tenants/{tenant}/import")
    async def import_history(tenant: str, file: UploadFile = File(...), business_name: str = Form(""),
                             actor: Actor = need("data")):
        raw = (await file.read()).decode("utf-8", errors="replace")
        if file.filename and file.filename.endswith(".jsonl"):
            threads = threads_from_jsonl(raw.splitlines())
        else:
            if not business_name:
                raise HTTPException(400, "business_name is needed for a WhatsApp export")
            threads = parse_whatsapp_export(raw, business_name)
        return run(actor, eng(tenant).import_threads, threads)

    @app.post("/api/tenants/{tenant}/demo-seed")
    def demo_seed(tenant: str, body: SeedIn, actor: Actor = need("data")):
        """Load synthetic history so the views can be tried without real data."""
        from .synth import VERTICALS, Generator

        if body.vertical not in VERTICALS:
            raise HTTPException(400, f"vertical must be one of {sorted(VERTICALS)}")
        g = Generator(body.vertical, body.seed)
        convs = g.history(body.conversations, datetime(2026, 1, 1))
        threads = threads_from_jsonl(json.dumps(c.to_dict(), ensure_ascii=False) for c in convs)
        e = eng(tenant)
        info = run(actor, e.import_threads, threads)
        res = run(actor, e.mine)
        return {**info, "proposals": len(res.proposals), "metrics": res.metrics}

    @app.post("/api/tenants/{tenant}/mine")
    def mine(tenant: str, actor: Actor = need("data")):
        res = run(actor, eng(tenant).mine)
        return {"proposals": [p.skill.skill for p in res.proposals], "noise": len(res.noise_ids),
                "metrics": res.metrics}

    @app.post("/api/tenants/{tenant}/unknowns/mine")
    def mine_unknowns(tenant: str, actor: Actor = need("data")):
        return {"proposals": [s.skill for s in run(actor, eng(tenant).mine_unknowns)]}

    @app.post("/api/tenants/{tenant}/marketplace")
    def marketplace(tenant: str, body: YamlIn, actor: Actor = need("data")):
        sk = run(actor, eng(tenant).import_marketplace, body.yaml)
        return {"skill": sk.skill, "rung": sk.trust_rung, "status": "proposed"}

    # ------------------------------------------------------------------ skills ---------------
    @app.get("/api/tenants/{tenant}/skills")
    def skills(tenant: str, actor: Actor = need("view")):
        pending = {r["skill"]: r for r in gov.requests(tenant, "pending")}
        out = []
        for h in store.heads(tenant):
            sk = store.skill(tenant, h["name"])
            st = json.loads(h["stats"])
            p = pending.get(sk.skill)
            out.append({"skill": sk.skill, "title": sk.title, "status": h["status"], "version": h["version"],
                        "rung": h["rung"], "rung_name": RUNG_NAMES[h["rung"]], "category": sk.category,
                        "sensitive": sk.is_sensitive, "sensitive_topics": sk.sensitive_topics,
                        "languages": sk.language, "evidence": sk.evidence.model_dump(),
                        "stats": {k: v for k, v in st.items() if k != "audit_pool"},
                        "audit_pool": len(st.get("audit_pool", [])),
                        "next_gate": next_gate(h["rung"], st, sk.is_sensitive, settings.trust),
                        "pending_promotion": {"id": p["id"], "to": p["to_rung"], "steps": p["steps"]} if p else None,
                        "example": sk.examples[0].in_ if sk.examples else "",
                        "example_reply": sk.examples[0].out if sk.examples else ""})
        return sorted(out, key=lambda x: -x["evidence"]["learned_from"])

    @app.get("/api/tenants/{tenant}/skills/{name}")
    def skill(tenant: str, name: str, actor: Actor = need("view")):
        sk = run(actor, store.skill, tenant, name)
        mem = store.memory(tenant, name)
        return {"yaml": sk.to_yaml(), "versions": [dict(v) for v in store.versions(tenant, name)],
                "evidence_chats": [{"conv_id": m.conv_id, "message": m.message, "reply": m.template}
                                   for m in mem[:20]]}

    @app.put("/api/tenants/{tenant}/skills/{name}")
    def edit(tenant: str, name: str, body: YamlIn, actor: Actor = need("skills")):
        return {"version": run(actor, eng(tenant).edit_skill, name, body.yaml).version}

    @app.post("/api/tenants/{tenant}/skills/{name}/approve")
    def approve(tenant: str, name: str, actor: Actor = need("skills")):
        return {"approved": run(actor, eng(tenant).approve, name).skill}

    @app.post("/api/tenants/{tenant}/skills/{name}/reject")
    def reject(tenant: str, name: str, actor: Actor = need("skills")):
        run(actor, eng(tenant).reject, name)
        return {"rejected": name}

    @app.post("/api/tenants/{tenant}/skills/{name}/rename")
    def rename(tenant: str, name: str, body: NameIn, actor: Actor = need("skills")):
        return {"skill": run(actor, eng(tenant).rename, name, body.name).skill}

    @app.post("/api/tenants/{tenant}/skills/{name}/merge")
    def merge(tenant: str, name: str, body: NameIn, actor: Actor = need("skills")):
        return {"skill": run(actor, eng(tenant).merge, name, body.name).skill}

    @app.post("/api/tenants/{tenant}/skills/{name}/rollback")
    def rollback(tenant: str, name: str, body: VersionIn, actor: Actor = need("rollback")):
        return {"version": run(actor, eng(tenant).rollback, name, body.version).version}

    @app.post("/api/tenants/{tenant}/skills/{name}/demote")
    def demote(tenant: str, name: str, body: DemoteIn, actor: Actor = need("demote")):
        reason = f"{actor.role} {actor.name}: {body.reason or 'moved down'}"
        return run(actor, eng(tenant).demote, name, body.to, reason)

    @app.get("/api/tenants/{tenant}/skills/{name}/regression")
    def regression(tenant: str, name: str, actor: Actor = need("view")):
        """Per-skill regression report: the current version replayed on frozen past chats (never
        mined), compared with the previous version, plus every learned change and its replay gate."""
        e = eng(tenant)
        cur = run(actor, store.skill, tenant, name)
        mem = store.memory(tenant, name)
        _, acc, n = e.replay_skill(name, cur, mem, cur, mem)
        versions = [dict(v) for v in store.versions(tenant, name)]
        older = [v["version"] for v in versions if v["version"] != cur.version]
        vs_prev = None
        if older:
            pv = older[-1]
            psk, pmem = store.skill(tenant, name, pv), store.memory(tenant, name, pv)
            b, a, n2 = e.replay_skill(name, psk, pmem, cur, mem)
            vs_prev = {"version": pv, "before": b, "after": a, "chats": n2, "regressed": a < b}
        diffs = [dict(r) for r in store.q("SELECT id, from_version, to_version, kind, description, replay_before, "
                                          "replay_after, replay_n, status, ts FROM diffs WHERE tenant=? AND skill=? "
                                          "ORDER BY id", (tenant, name))]
        h = store.head(tenant, name)
        min_n = settings.learning.min_replay_chats
        if h["status"] != "approved":
            verdict = "not live: replay routes only to approved skills"
        elif n < min_n:
            verdict = f"too few replay chats ({n}, need {min_n}); a person decides on changes"
        elif vs_prev and vs_prev["regressed"]:
            verdict = "regressed against the previous version"
        else:
            verdict = "no regression"
        return {"skill": name, "version": cur.version, "rung": h["rung"], "status": h["status"],
                "replay": {"chats": n, "accuracy": acc}, "vs_previous": vs_prev, "verdict": verdict,
                "diffs": diffs, "versions": versions, "promotions": gov.requests(tenant, skill=name)}

    @app.get("/api/tenants/{tenant}/skills/{name}/audit-sample")
    def audit_sample(tenant: str, name: str, actor: Actor = need("view")):
        e = eng(tenant)
        rows = run(actor, e.audit_sample, name)
        return [{**r, "draft_for_owner": unmask(r["draft"], e._vaults.get(r["id"], {}))} for r in rows]

    @app.post("/api/tenants/{tenant}/skills/{name}/audit-review")
    def audit_review(tenant: str, name: str, body: AuditReviewIn, actor: Actor = need("skills")):
        return {"demotion": run(actor, eng(tenant).audit_review, name, body.verdicts)}

    # ------------------------------------------------------------------ messages & queue -----
    @app.post("/api/tenants/{tenant}/messages")
    def message(tenant: str, body: MessageIn, actor: Actor = need("message")):
        return run(actor, eng(tenant).handle, body.text, body.customer,
                   [body.customer_name] if body.customer_name else None)

    @app.get("/api/tenants/{tenant}/inbox")
    def inbox(tenant: str, limit: int = 50, actor: Actor = need("view")):
        vaults = eng(tenant)._vaults
        rows = store.q("SELECT id, ts, skill, version, rung, confidence, path, message, draft, status, evidence "
                       "FROM drafts WHERE tenant=? AND status IN ('pending','escalated','unknown','shadow') "
                       "ORDER BY id DESC LIMIT ?", (tenant, limit))
        return [{**dict(r), "evidence": json.loads(r["evidence"] or "{}"),
                 "draft_for_owner": unmask(r["draft"] or "", vaults.get(r["id"], {}))} for r in rows]

    @app.get("/api/tenants/{tenant}/sent")
    def sent(tenant: str, limit: int = 30, actor: Actor = need("view")):
        rows = store.q("SELECT id, ts, skill, rung, message, draft, final, status, outcome FROM drafts WHERE "
                       "tenant=? AND status IN ('sent','auto_sent','owner_replied') ORDER BY id DESC LIMIT ?",
                       (tenant, limit))
        return [dict(r) for r in rows]

    @app.post("/api/tenants/{tenant}/drafts/{draft_id}/send")
    def send(tenant: str, draft_id: int, body: SendIn, actor: Actor = need("reply")):
        return run(actor, eng(tenant).owner_act, draft_id, body.final_text, body.make_rule)

    @app.post("/api/tenants/{tenant}/drafts/{draft_id}/complaint")
    def complaint(tenant: str, draft_id: int, actor: Actor = need("reply")):
        return run(actor, eng(tenant).complaint, draft_id)

    # ------------------------------------------------------------------ learning -------------
    @app.get("/api/tenants/{tenant}/diffs")
    def diffs(tenant: str, actor: Actor = need("view")):
        rows = store.q("SELECT id, skill, from_version, to_version, kind, description, replay_before, replay_after, "
                       "replay_n, status, ts FROM diffs WHERE tenant=? ORDER BY id DESC", (tenant,))
        return [dict(r) for r in rows]

    @app.post("/api/tenants/{tenant}/diffs/{diff_id}/override")
    def override(tenant: str, diff_id: int, actor: Actor = need("policy_change")):
        return run(actor, eng(tenant).override_diff, diff_id)

    @app.post("/api/tenants/{tenant}/replay")
    def replay(tenant: str, actor: Actor = need("replay")):
        res = run(actor, eng(tenant).replay_all)
        with acting(actor):
            store.audit(tenant, "replay_run", detail={k: v for k, v in res.items() if k != "per_skill"})
        return res

    # ------------------------------------------------------------------ promotions -----------
    @app.get("/api/tenants/{tenant}/promotions")
    def promotions(tenant: str, status: str | None = None, actor: Actor = need("view")):
        return gov.requests(tenant, status)

    @app.post("/api/tenants/{tenant}/promotions/{req_id}/approve")
    def promotion_approve(tenant: str, req_id: int, body: DecideIn, actor: Actor = need("promotion_decide")):
        return run(actor, gov.decide, eng(tenant), req_id, actor, True, body.note)

    @app.post("/api/tenants/{tenant}/promotions/{req_id}/reject")
    def promotion_reject(tenant: str, req_id: int, body: DecideIn, actor: Actor = need("promotion_decide")):
        return run(actor, gov.decide, eng(tenant), req_id, actor, False, body.note)

    @app.get("/api/tenants/{tenant}/governance/policy")
    def get_policy(tenant: str, actor: Actor = need("view")):
        return gov.policy(tenant)

    @app.put("/api/tenants/{tenant}/governance/policy")
    def put_policy(tenant: str, body: ChainsIn, actor: Actor = need("governance")):
        return run(actor, gov.set_chains, tenant, body.chains)

    # ------------------------------------------------------------------ users ----------------
    @app.get("/api/tenants/{tenant}/users")
    def users(tenant: str, actor: Actor = need("users_view")):
        return gov.users(tenant)

    @app.post("/api/tenants/{tenant}/users")
    def add_user(tenant: str, body: UserIn, actor: Actor = need("users")):
        return run(actor, gov.add_user, body.email, body.name, body.role, [tenant], actor)

    @app.patch("/api/tenants/{tenant}/users/{user_id}")
    def patch_user(tenant: str, user_id: str, body: UserPatch, actor: Actor = need("users")):
        return run(actor, gov.update_user, tenant, user_id, actor, body.role, body.active)

    # ------------------------------------------------------------------ audit & reports ------
    def audit_rows(tenant: str, kind, skill, action, actor_id, since, until, limit, offset):
        where, args = ["tenant=?"], [tenant]
        for col, val in (("kind", kind), ("skill", skill), ("action", action)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        if actor_id:
            where.append("json_extract(detail, '$.actor.id')=?")
            args.append(actor_id)
        if since:
            where.append("ts>=?")
            args.append(since)
        if until:
            where.append("ts<=?")
            args.append(until + ("T23:59:59" if len(until) == 10 else ""))
        sql = " WHERE " + " AND ".join(where)
        total = store.q("SELECT COUNT(*) c FROM audit" + sql, tuple(args))[0]["c"]
        rows = store.q("SELECT * FROM audit" + sql + " ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
        return total, [{**dict(r), "detail": json.loads(r["detail"] or "{}")} for r in rows]

    @app.get("/api/tenants/{tenant}/audit")
    def audit(tenant: str, response: Response, limit: int = 100, offset: int = 0, kind: str | None = None,
              skill: str | None = None, action: str | None = None, actor_id: str | None = None,
              since: str | None = None, until: str | None = None, actor: Actor = need("view")):
        total, rows = audit_rows(tenant, kind, skill, action, actor_id, since, until, min(limit, 1000), offset)
        response.headers["X-Total-Count"] = str(total)
        return rows

    @app.get("/api/tenants/{tenant}/audit-kinds")
    def audit_kinds(tenant: str, actor: Actor = need("view")):
        return [r["kind"] for r in store.q("SELECT DISTINCT kind FROM audit WHERE tenant=? ORDER BY kind", (tenant,))]

    @app.get("/api/tenants/{tenant}/audit.csv")
    def audit_csv(tenant: str, kind: str | None = None, skill: str | None = None, action: str | None = None,
                  actor_id: str | None = None, since: str | None = None, until: str | None = None,
                  actor: Actor = need("audit_export")):
        _, rows = audit_rows(tenant, kind, skill, action, actor_id, since, until, 50000, 0)

        def cell(v):
            s = "" if v is None else str(v)
            return "'" + s if isinstance(v, str) and s[:1] in ("=", "+", "-", "@", "\t", "\r") else s

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["id", "ts", "tenant", "kind", "skill", "version", "rung", "confidence", "path", "action",
                    "cost_inr", "actor_id", "actor_name", "actor_role", "detail_json"])
        for r in rows:
            a = r["detail"].get("actor", {}) if isinstance(r["detail"], dict) else {}
            w.writerow([cell(r[k]) for k in ("id", "ts", "tenant", "kind", "skill", "version", "rung", "confidence",
                                             "path", "action", "cost_inr")] +
                       [cell(a.get("id")), cell(a.get("name")), cell(a.get("role")),
                        cell(json.dumps(r["detail"], ensure_ascii=False))])
        with acting(actor):
            store.audit(tenant, "audit_export", detail={"rows": len(rows), "filters": {
                "kind": kind, "skill": skill, "action": action, "actor_id": actor_id, "since": since,
                "until": until}})
        name = f"kaushal-audit-{tenant}-{datetime.now():%Y%m%d-%H%M}.csv"
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/tenants/{tenant}/report")
    def report(tenant: str, actor: Actor = need("view")):
        return {**eng(tenant).skill_report(), "serving": eng(tenant).metrics()}

    @app.get("/api/tenants/{tenant}/dashboard")
    def dashboard(tenant: str, actor: Actor = need("view")):
        by_status: dict[str, int] = {}
        by_rung = [0, 0, 0, 0]
        for h in store.heads(tenant):
            by_status[h["status"]] = by_status.get(h["status"], 0) + 1
            if h["status"] == "approved":
                by_rung[h["rung"]] += 1
        queue = {r["status"]: r["c"] for r in store.q("SELECT status, COUNT(*) c FROM drafts WHERE tenant=? AND "
                                                      "status IN ('pending','escalated','unknown','shadow') "
                                                      "GROUP BY status", (tenant,))}
        pend = gov.requests(tenant, "pending")
        mine = [p for p in pend if next(s for s in p["steps"] if s["status"] == "waiting")["role"] == actor.role]
        diffs_waiting = store.q("SELECT COUNT(*) c FROM diffs WHERE tenant=? AND status IN ('blocked','needs_owner')",
                                (tenant,))[0]["c"]
        _, recent = audit_rows(tenant, None, None, None, None, None, None, 8, 0)
        return {"tenant": tenant, "mode": gov.policy(tenant)["mode"], "skills": by_status, "by_rung": by_rung,
                "rung_names": RUNG_NAMES, "queue": queue, "queue_total": sum(queue.values()),
                "promotions_pending": len(pend), "promotions_for_my_role": len(mine),
                "diffs_waiting": diffs_waiting, "serving": eng(tenant).metrics(), "recent": recent,
                "you": {"id": actor.id, "name": actor.name, "role": actor.role, "signed_in": actor.signed_in}}

    return app


app = None


def get_app() -> FastAPI:  # for `uvicorn kaushal_os.api:get_app --factory`
    return create_app()
