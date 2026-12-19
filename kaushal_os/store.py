"""Registry and memory store. SQLite locally; the same methods map onto Postgres + pgvector.

Nothing raw is stored: every message reaching this layer is already PII-masked.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime

from .llm import MemoryItem
from .skill_spec import Skill, dump_yaml, load_yaml

SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
  tenant TEXT, name TEXT, version TEXT, yaml TEXT, created_at TEXT, note TEXT,
  PRIMARY KEY (tenant, name, version));
CREATE TABLE IF NOT EXISTS heads (
  tenant TEXT, name TEXT, version TEXT, status TEXT, rung INTEGER, stats TEXT,
  PRIMARY KEY (tenant, name));
CREATE TABLE IF NOT EXISTS memory (
  tenant TEXT, name TEXT, version TEXT, items TEXT, PRIMARY KEY (tenant, name, version));
CREATE TABLE IF NOT EXISTS history (
  tenant TEXT, conv_id TEXT, message TEXT, reply TEXT, ts TEXT, label TEXT, frozen INTEGER DEFAULT 0,
  stale INTEGER DEFAULT 0, PRIMARY KEY (tenant, conv_id));
CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, ts TEXT, conv_id TEXT, skill TEXT, version TEXT,
  rung INTEGER, confidence REAL, path TEXT, message TEXT, draft TEXT, status TEXT, final TEXT,
  outcome TEXT, evidence TEXT);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, ts TEXT, kind TEXT, conv_id TEXT, skill TEXT,
  version TEXT, rung INTEGER, confidence REAL, path TEXT, action TEXT, cost_inr REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS corrections (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, skill TEXT, version TEXT, message TEXT, draft TEXT,
  final TEXT, signature TEXT, explicit INTEGER, consumed_by INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS diffs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, skill TEXT, from_version TEXT, to_version TEXT,
  kind TEXT, description TEXT, replay_before REAL, replay_after REAL, replay_n INTEGER, status TEXT,
  candidate_yaml TEXT, candidate_memory TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS unknowns (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, ts TEXT, conv_id TEXT, message TEXT, suggested TEXT,
  owner_reply TEXT, mined INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS audit_tenant ON audit(tenant, kind);
CREATE INDEX IF NOT EXISTS drafts_tenant ON drafts(tenant, status);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._cache: dict = {}
        self.db.executescript(SCHEMA)
        self.db.commit()

    @contextmanager
    def tx(self):
        with self.lock:
            try:
                yield self.db
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # ---- skills ----------------------------------------------------------------------------
    def save_skill(self, skill: Skill, items: list[MemoryItem], status: str, note: str = "") -> None:
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO skills VALUES (?,?,?,?,?,?)",
                       (skill.owner, skill.skill, skill.version, dump_yaml(skill), now(), note))
            db.execute("INSERT OR REPLACE INTO memory VALUES (?,?,?,?)",
                       (skill.owner, skill.skill, skill.version, json.dumps([asdict(i) for i in items],
                                                                             ensure_ascii=False)))
            prev = db.execute("SELECT stats FROM heads WHERE tenant=? AND name=?",
                              (skill.owner, skill.skill)).fetchone()
            stats = prev["stats"] if prev else json.dumps(fresh_stats())
            db.execute("INSERT OR REPLACE INTO heads VALUES (?,?,?,?,?,?)",
                       (skill.owner, skill.skill, skill.version, status, skill.trust_rung, stats))

    def heads(self, tenant: str, status: str | None = None) -> list[sqlite3.Row]:
        if status:
            return self.q("SELECT * FROM heads WHERE tenant=? AND status=? ORDER BY name", (tenant, status))
        return self.q("SELECT * FROM heads WHERE tenant=? ORDER BY name", (tenant,))

    def head(self, tenant: str, name: str) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM heads WHERE tenant=? AND name=?", (tenant, name))
        return rows[0] if rows else None

    def skill(self, tenant: str, name: str, version: str | None = None) -> Skill:
        if version is None:
            h = self.head(tenant, name)
            if not h:
                raise KeyError(name)
            version = h["version"]
        row = self.q("SELECT yaml FROM skills WHERE tenant=? AND name=? AND version=?", (tenant, name, version))
        if not row:
            raise KeyError(f"{name}@{version}")
        key = (tenant, name, version, row[0]["yaml"])
        if key not in self._cache:
            self._cache[key] = load_yaml(row[0]["yaml"])
        s = self._cache[key].model_copy(deep=True)
        h = self.head(tenant, name)
        if h and h["version"] == version:
            s.trust_rung = h["rung"]  # rung lives on the head; it is earned, not authored
        return s

    def versions(self, tenant: str, name: str) -> list[sqlite3.Row]:
        return self.q("SELECT version, created_at, note FROM skills WHERE tenant=? AND name=? ORDER BY created_at",
                      (tenant, name))

    def memory(self, tenant: str, name: str, version: str | None = None) -> list[MemoryItem]:
        if version is None:
            version = self.head(tenant, name)["version"]
        row = self.q("SELECT items FROM memory WHERE tenant=? AND name=? AND version=?", (tenant, name, version))
        return [MemoryItem(**d) for d in json.loads(row[0]["items"])] if row else []

    def set_head(self, tenant: str, name: str, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v) if k == "stats" else v for k, v in fields.items()]
        with self.tx() as db:
            db.execute(f"UPDATE heads SET {cols} WHERE tenant=? AND name=?", (*vals, tenant, name))

    def stats(self, tenant: str, name: str) -> dict:
        h = self.head(tenant, name)
        return json.loads(h["stats"]) if h else fresh_stats()

    def delete_head(self, tenant: str, name: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM heads WHERE tenant=? AND name=?", (tenant, name))

    # ---- history / replay set ------------------------------------------------------------------
    def add_history(self, tenant: str, rows: list[tuple[str, str, str, str, dict, int]]) -> None:
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO history (tenant, conv_id, message, reply, ts, label, frozen) "
                           "VALUES (?,?,?,?,?,?,?)",
                           [(tenant, c, m, r, ts, json.dumps(lab), f) for c, m, r, ts, lab, f in rows])

    def frozen(self, tenant: str, include_stale: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM history WHERE tenant=? AND frozen=1" + ("" if include_stale else " AND stale=0")
        return self.q(sql + " ORDER BY conv_id", (tenant,))

    # ---- audit -------------------------------------------------------------------------------
    def audit(self, tenant: str, kind: str, *, conv_id: str = "", skill: str = "", version: str = "",
              rung: int | None = None, confidence: float | None = None, path: str = "", action: str = "",
              cost_inr: float = 0.0, detail: dict | None = None, ts: str | None = None) -> int:
        with self.tx() as db:
            cur = db.execute("INSERT INTO audit (tenant, ts, kind, conv_id, skill, version, rung, confidence, path, "
                             "action, cost_inr, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             (tenant, ts or now(), kind, conv_id, skill, version, rung, confidence, path, action,
                              cost_inr, json.dumps(detail or {}, ensure_ascii=False)))
            return cur.lastrowid


def fresh_stats() -> dict:
    return {"n": 0, "ok": 0, "unchanged": 0, "complaints": 0, "auto_sent": 0, "audit_pool": [],
            "rung_history": []}
