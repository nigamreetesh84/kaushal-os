"""FastAPI service and owner dashboard. Prototype only: no authentication, single process.

Run:  python -m kaushal_os serve   (then open http://127.0.0.1:8000)
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .channels import parse_whatsapp_export, threads_from_jsonl
from .config import Settings
from .engine import Engine
from .llm import large_model_from_env
from .skill_spec import json_schema, validate
from .store import Store

WEB = Path(__file__).parent / "web"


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


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(title="Kaushal OS (prototype)", version="0.1.0")
    store = Store(db_path or os.environ.get("KAUSHAL_DB", "kaushal.db"))
    engines: dict[str, Engine] = {}
    settings = Settings()

    def eng(tenant: str) -> Engine:
        if tenant not in engines:
            engines[tenant] = Engine(tenant, store, settings, large=large_model_from_env())
        return engines[tenant]

    def guard(fn, *a, **k):
        try:
            return fn(*a, **k)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/api/schema")
    def schema():
        return json_schema()

    @app.post("/api/validate")
    def validate_yaml(body: YamlIn):
        rep = validate(body.yaml)
        return {"ok": rep.ok, "errors": rep.errors, "warnings": rep.warnings}

    @app.get("/api/tenants")
    def tenants():
        return sorted({r["tenant"] for r in store.q("SELECT DISTINCT tenant FROM heads")} | set(engines))

    @app.post("/api/tenants/{tenant}/import")
    async def import_history(tenant: str, file: UploadFile = File(...), business_name: str = Form("")):
        raw = (await file.read()).decode("utf-8", errors="replace")
        if file.filename and file.filename.endswith(".jsonl"):
            threads = threads_from_jsonl(raw.splitlines())
        else:
            if not business_name:
                raise HTTPException(400, "business_name is needed for a WhatsApp export")
            threads = parse_whatsapp_export(raw, business_name)
        return eng(tenant).import_threads(threads)

    @app.post("/api/tenants/{tenant}/demo-seed")
    def demo_seed(tenant: str, body: SeedIn):
        """Load synthetic history so the dashboard can be tried without real data."""
        from .synth import Generator

        g = Generator(body.vertical, body.seed)
        convs = g.history(body.conversations, datetime(2026, 1, 1))
        threads = threads_from_jsonl(json.dumps(c.to_dict(), ensure_ascii=False) for c in convs)
        info = eng(tenant).import_threads(threads)
        res = eng(tenant).mine()
        return {**info, "proposals": len(res.proposals), "metrics": res.metrics}

    @app.post("/api/tenants/{tenant}/mine")
    def mine(tenant: str):
        res = eng(tenant).mine()
        return {"proposals": [p.skill.skill for p in res.proposals], "noise": len(res.noise_ids),
                "metrics": res.metrics}

    @app.get("/api/tenants/{tenant}/skills")
    def skills(tenant: str):
        out = []
        for h in store.heads(tenant):
            sk = store.skill(tenant, h["name"])
            st = json.loads(h["stats"])
            out.append({"skill": sk.skill, "title": sk.title, "status": h["status"], "version": h["version"],
                        "rung": h["rung"], "category": sk.category, "languages": sk.language,
                        "evidence": sk.evidence.model_dump(), "stats": {k: v for k, v in st.items()
                                                                        if k != "audit_pool"},
                        "example": sk.examples[0].in_ if sk.examples else ""})
        return sorted(out, key=lambda x: -x["evidence"]["learned_from"])

    @app.get("/api/tenants/{tenant}/skills/{name}")
    def skill(tenant: str, name: str):
        sk = guard(store.skill, tenant, name)
        mem = store.memory(tenant, name)
        return {"yaml": sk.to_yaml(), "versions": [dict(v) for v in store.versions(tenant, name)],
                "evidence_chats": [{"conv_id": m.conv_id, "message": m.message, "reply": m.template}
                                   for m in mem[:20]]}

    @app.put("/api/tenants/{tenant}/skills/{name}")
    def edit(tenant: str, name: str, body: YamlIn):
        return {"version": guard(eng(tenant).edit_skill, name, body.yaml).version}

    @app.post("/api/tenants/{tenant}/skills/{name}/approve")
    def approve(tenant: str, name: str):
        return {"approved": guard(eng(tenant).approve, name).skill}

    @app.post("/api/tenants/{tenant}/skills/{name}/reject")
    def reject(tenant: str, name: str):
        guard(eng(tenant).reject, name)
        return {"rejected": name}

    @app.post("/api/tenants/{tenant}/skills/{name}/rename")
    def rename(tenant: str, name: str, body: NameIn):
        return {"skill": guard(eng(tenant).rename, name, body.name).skill}

    @app.post("/api/tenants/{tenant}/skills/{name}/merge")
    def merge(tenant: str, name: str, body: NameIn):
        return {"skill": guard(eng(tenant).merge, name, body.name).skill}

    @app.post("/api/tenants/{tenant}/skills/{name}/rollback")
    def rollback(tenant: str, name: str, body: VersionIn):
        return {"version": guard(eng(tenant).rollback, name, body.version).version}

    @app.post("/api/tenants/{tenant}/messages")
    def message(tenant: str, body: MessageIn):
        return eng(tenant).handle(body.text, body.customer, [body.customer_name] if body.customer_name else None)

    @app.get("/api/tenants/{tenant}/inbox")
    def inbox(tenant: str, limit: int = 50):
        rows = store.q("SELECT id, ts, skill, version, rung, confidence, path, message, draft, status, evidence "
                       "FROM drafts WHERE tenant=? AND status IN ('pending','escalated','unknown','shadow') "
                       "ORDER BY id DESC LIMIT ?", (tenant, limit))
        return [{**dict(r), "evidence": json.loads(r["evidence"] or "{}")} for r in rows]

    @app.post("/api/tenants/{tenant}/drafts/{draft_id}/send")
    def send(tenant: str, draft_id: int, body: SendIn):
        return guard(eng(tenant).owner_act, draft_id, body.final_text, body.make_rule)

    @app.post("/api/tenants/{tenant}/drafts/{draft_id}/complaint")
    def complaint(tenant: str, draft_id: int):
        return guard(eng(tenant).complaint, draft_id)

    @app.get("/api/tenants/{tenant}/diffs")
    def diffs(tenant: str):
        rows = store.q("SELECT id, skill, from_version, to_version, kind, description, replay_before, replay_after, "
                       "replay_n, status, ts FROM diffs WHERE tenant=? ORDER BY id DESC", (tenant,))
        return [dict(r) for r in rows]

    @app.post("/api/tenants/{tenant}/diffs/{diff_id}/override")
    def override(tenant: str, diff_id: int):
        return guard(eng(tenant).override_diff, diff_id)

    @app.get("/api/tenants/{tenant}/audit")
    def audit(tenant: str, limit: int = 100):
        rows = store.q("SELECT * FROM audit WHERE tenant=? ORDER BY id DESC LIMIT ?", (tenant, limit))
        return [{**dict(r), "detail": json.loads(r["detail"] or "{}")} for r in rows]

    @app.get("/api/tenants/{tenant}/report")
    def report(tenant: str):
        return {**eng(tenant).skill_report(), "serving": eng(tenant).metrics()}

    @app.post("/api/tenants/{tenant}/replay")
    def replay(tenant: str):
        return eng(tenant).replay_all()

    @app.post("/api/tenants/{tenant}/unknowns/mine")
    def mine_unknowns(tenant: str):
        return {"proposals": [s.skill for s in eng(tenant).mine_unknowns()]}

    @app.post("/api/tenants/{tenant}/marketplace")
    def marketplace(tenant: str, body: YamlIn):
        sk = guard(eng(tenant).import_marketplace, body.yaml)
        return {"skill": sk.skill, "rung": sk.trust_rung, "status": "proposed"}

    return app


app = None


def get_app() -> FastAPI:  # for `uvicorn kaushal_os.api:get_app --factory`
    return create_app()
