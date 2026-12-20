"""Both views on one backend: pages, single-shop mode, roles enforced in the API, approval
chains for promotions, regression reports, audit filters and CSV export."""
import csv
import io
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from kaushal_os.api import create_app
from kaushal_os.governance import acting
from kaushal_os.store import fresh_stats


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def _meet_gate(app, tenant, name, n=60):
    """Give a skill enough good decisions to pass its next evidence gate, then let the engine check."""
    st = fresh_stats()
    st.update(n=n, ok=n, unchanged=n)
    app.state.store.set_head(tenant, name, stats=st)
    return app.state.eng(tenant)._maybe_promote(name)


@pytest.fixture(scope="module")
def org(tmp_path_factory):
    app = create_app(str(tmp_path_factory.mktemp("org") / "k.db"))
    gov = app.state.gov
    people = {
        "owner": gov.add_user("owner@org.example", "Olivia Owner", "owner", ["*"]),
        "reviewer": gov.add_user("rev@org.example", "Rahul Reviewer", "reviewer", ["branch_a"]),
        "compliance": gov.add_user("comp@org.example", "Chitra Compliance", "compliance", ["*"]),
        "admin": gov.add_user("admin@org.example", "=HYPERLINK(1)", "admin", ["*"]),
        "other": gov.add_user("rev.b@org.example", "Bina Reviewer", "reviewer", ["branch_b"]),
    }
    c = TestClient(app)
    tok = {k: c.post("/api/auth/sso/stub-login", json={"email": u["email"]}).json()["token"] for k, u in people.items()}
    r = c.post("/api/tenants/branch_a/demo-seed", json={"vertical": "coaching", "conversations": 500},
               headers=_auth(tok["admin"]))
    assert r.status_code == 200 and r.json()["proposals"] >= 4
    return app, c, tok, people


def test_pages_are_served(tmp_path):
    c = TestClient(create_app(str(tmp_path / "k.db")))
    for path in ("/", "/owner", "/console", "/classic"):
        r = c.get(path)
        assert r.status_code == 200 and "<html" in r.text.lower(), path


def test_single_shop_needs_no_signin_and_owner_allows_auto_send(tmp_path):
    app = create_app(str(tmp_path / "k.db"))
    c = TestClient(app)
    assert c.post("/api/tenants/shop/demo-seed", json={"vertical": "coaching", "conversations": 500}).status_code == 200
    name = c.get("/api/tenants/shop/skills").json()[0]["skill"]
    assert c.post(f"/api/tenants/shop/skills/{name}/approve").status_code == 200
    # rungs 1 and 2 need no tap in a single shop: the engine promotes when the gates are met
    assert _meet_gate(app, "shop", name)["to"] == 1
    assert _meet_gate(app, "shop", name, n=120)["to"] == 2
    sk = next(s for s in c.get("/api/tenants/shop/skills").json() if s["skill"] == name)
    if sk["sensitive"]:
        pytest.skip("first skill is sensitive and capped at rung 2")
    # auto-send (rung 3) waits for the owner's tap
    req = _meet_gate(app, "shop", name, n=250)
    assert req["pending_request"] and req["chain"] == ["owner"]
    sk = next(s for s in c.get("/api/tenants/shop/skills").json() if s["skill"] == name)
    assert sk["rung"] == 2 and sk["pending_promotion"]["to"] == 3
    r = c.post(f"/api/tenants/shop/promotions/{req['pending_request']}/approve", json={})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    sk = next(s for s in c.get("/api/tenants/shop/skills").json() if s["skill"] == name)
    assert sk["rung"] == 3 and sk["rung_name"] == "Auto within limits"
    # the phone view's queue: a message lands with an unmasked preview for the owner
    msg = c.post("/api/tenants/shop/messages", json={"text": sk["example"], "customer_name": "Asha"}).json()
    if msg["action"] != "auto_sent":
        item = next(d for d in c.get("/api/tenants/shop/inbox").json() if d["id"] == msg["draft_id"])
        assert "Asha" in item["draft_for_owner"] or "<NAME>" not in item["draft"]


def test_signin_required_and_roles_enforced_by_api(org):
    app, c, tok, people = org
    assert c.get("/api/tenants/branch_a/skills").status_code == 401
    assert c.get("/api/tenants/branch_a/skills", headers=_auth("not-a-token")).status_code == 401
    skills = c.get("/api/tenants/branch_a/skills", headers=_auth(tok["compliance"])).json()
    name = skills[0]["skill"]
    # admin manages data and users but cannot approve skills or send replies
    r = c.post(f"/api/tenants/branch_a/skills/{name}/approve", headers=_auth(tok["admin"]))
    assert r.status_code == 403 and "admin" in r.json()["detail"]
    assert c.post(f"/api/tenants/branch_a/skills/{name}/approve", headers=_auth(tok["reviewer"])).status_code == 200
    # a reviewer of another branch cannot touch this one
    assert c.get("/api/tenants/branch_a/skills", headers=_auth(tok["other"])).status_code == 403
    msg = c.post("/api/tenants/branch_a/messages", json={"text": skills[0]["example"]},
                 headers=_auth(tok["reviewer"])).json()
    for role in ("admin", "compliance"):
        assert c.post(f"/api/tenants/branch_a/drafts/{msg['draft_id']}/send", json={},
                      headers=_auth(tok[role])).status_code == 403
    assert c.post(f"/api/tenants/branch_a/drafts/{msg['draft_id']}/send", json={},
                  headers=_auth(tok["reviewer"])).status_code == 200
    # denials are in the audit log with who tried
    denied = c.get("/api/tenants/branch_a/audit?kind=access_denied", headers=_auth(tok["compliance"]))
    assert int(denied.headers["X-Total-Count"]) >= 3
    assert {d["detail"]["actor"]["role"] for d in denied.json()} >= {"admin", "compliance"}
    # the approve that went through carries the reviewer as actor
    ok = c.get("/api/tenants/branch_a/audit?kind=approve", headers=_auth(tok["compliance"])).json()
    assert ok[0]["detail"]["actor"]["id"] == people["reviewer"]["id"]
    # tenant list shows a signed-in user's branches only
    assert "branch_a" not in c.get("/api/tenants").json()
    assert "branch_a" in c.get("/api/tenants", headers=_auth(tok["reviewer"])).json()


def test_user_admin_rules(org):
    app, c, tok, people = org
    h = _auth(tok["admin"])
    assert c.post("/api/tenants/branch_a/users", json={"email": "boss@org.example", "role": "owner"},
                  headers=h).status_code == 403
    assert c.patch(f"/api/tenants/branch_a/users/{people['admin']['id']}", json={"role": "owner"},
                   headers=h).status_code == 403
    assert c.patch(f"/api/tenants/branch_a/users/{people['owner']['id']}", json={"active": False},
                   headers=h).status_code == 403
    assert c.post("/api/tenants/branch_a/users", json={"email": "rev2@org.example", "name": "New", "role": "reviewer"},
                  headers=_auth(tok["reviewer"])).status_code == 403
    r = c.post("/api/tenants/branch_a/users", json={"email": "temp@org.example", "name": "Temp", "role": "reviewer"},
               headers=h)
    assert r.status_code == 200
    t = c.post("/api/auth/sso/stub-login", json={"email": "temp@org.example"}).json()["token"]
    assert c.get("/api/tenants/branch_a/skills", headers=_auth(t)).status_code == 200
    assert c.patch(f"/api/tenants/branch_a/users/{r.json()['id']}", json={"active": False}, headers=h).status_code == 200
    assert c.get("/api/tenants/branch_a/skills", headers=_auth(t)).status_code == 401  # signed out at once
    assert c.get("/api/tenants/branch_a/users", headers=_auth(tok["reviewer"])).status_code == 403


def test_policy_editing(org):
    app, c, tok, _ = org
    url = "/api/tenants/branch_a/governance/policy"
    assert c.get(url, headers=_auth(tok["reviewer"])).json()["mode"] == "enterprise"
    good = {"chains": {"1": ["reviewer"], "2": ["reviewer", "compliance"], "3": ["reviewer", "compliance", "owner"]}}
    assert c.put(url, json=good, headers=_auth(tok["reviewer"])).status_code == 403
    assert c.put(url, json={"chains": {"1": ["boss"]}}, headers=_auth(tok["admin"])).status_code == 400
    assert c.put(url, json={"chains": {"1": ["reviewer"]}}, headers=_auth(tok["admin"])).status_code == 400  # no rung 3
    assert c.put(url, json={"chains": {"1": ["reviewer", "reviewer"], "3": ["owner"]}},
                 headers=_auth(tok["admin"])).status_code == 400
    assert c.put(url, json=good, headers=_auth(tok["admin"])).status_code == 200


def test_promotion_chain_in_order_by_different_people(org):
    app, c, tok, people = org
    gov = app.state.gov
    c.put("/api/tenants/branch_a/governance/policy", headers=_auth(tok["admin"]),
          json={"chains": {"1": ["reviewer", "compliance"], "2": ["reviewer", "compliance"],
                           "3": ["reviewer", "compliance", "owner"]}})
    skills = c.get("/api/tenants/branch_a/skills", headers=_auth(tok["reviewer"])).json()
    name = next(s["skill"] for s in skills if s["status"] == "proposed")
    c.post(f"/api/tenants/branch_a/skills/{name}/approve", headers=_auth(tok["reviewer"]))
    req = _meet_gate(app, "branch_a", name)
    rid = req["pending_request"]
    assert req["chain"] == ["reviewer", "compliance"]
    assert _meet_gate(app, "branch_a", name, n=70) is None  # no duplicate while one is pending
    base = f"/api/tenants/branch_a/promotions/{rid}"
    assert c.post(base + "/approve", json={}, headers=_auth(tok["compliance"])).status_code == 403  # out of order
    assert c.post(base + "/approve", json={}, headers=_auth(tok["admin"])).status_code == 403
    r = c.post(base + "/approve", json={"note": "fine"}, headers=_auth(tok["reviewer"])).json()
    assert r["status"] == "pending" and r["steps"][0]["by"] == people["reviewer"]["id"]
    sk = next(s for s in c.get("/api/tenants/branch_a/skills", headers=_auth(tok["reviewer"])).json() if s["skill"] == name)
    assert sk["rung"] == 0  # nothing moves until the whole chain approves
    # the same person cannot also take the compliance step, even after a role change
    c.patch(f"/api/tenants/branch_a/users/{people['reviewer']['id']}", json={"role": "compliance"}, headers=_auth(tok["owner"]))
    t2 = c.post("/api/auth/sso/stub-login", json={"email": people["reviewer"]["email"]}).json()["token"]
    r = c.post(base + "/approve", json={}, headers=_auth(t2))
    assert r.status_code == 403 and "two steps" in r.json()["detail"]
    c.patch(f"/api/tenants/branch_a/users/{people['reviewer']['id']}", json={"role": "reviewer"}, headers=_auth(tok["owner"]))
    tok["reviewer"] = c.post("/api/auth/sso/stub-login", json={"email": people["reviewer"]["email"]}).json()["token"]
    r = c.post(base + "/approve", json={"note": "replay ok"}, headers=_auth(tok["compliance"])).json()
    assert r["status"] == "approved"
    sk = next(s for s in c.get("/api/tenants/branch_a/skills", headers=_auth(tok["reviewer"])).json() if s["skill"] == name)
    assert sk["rung"] == 1
    kinds = [a["kind"] for a in c.get("/api/tenants/branch_a/audit?skill=" + name, headers=_auth(tok["compliance"])).json()]
    assert {"promotion_requested", "promotion_step_approved", "promotion_approved", "promote"} <= set(kinds)

    # a pending request goes stale when compliance moves the skill down
    req2 = _meet_gate(app, "branch_a", name, n=120)
    assert req2["to"] == 2
    assert c.post(f"/api/tenants/branch_a/skills/{name}/demote", json={"to": 0, "reason": "audit finding"},
                  headers=_auth(tok["reviewer"])).status_code == 403
    assert c.post(f"/api/tenants/branch_a/skills/{name}/demote", json={"to": 0, "reason": "audit finding"},
                  headers=_auth(tok["compliance"])).status_code == 200
    assert gov.request("branch_a", req2["pending_request"])["status"] == "stale"

    # a rejected request is not asked again until more evidence comes in
    req3 = _meet_gate(app, "branch_a", name, n=60)
    c.post(f"/api/tenants/branch_a/promotions/{req3['pending_request']}/reject", json={"note": "not yet"},
           headers=_auth(tok["reviewer"]))
    assert gov.request("branch_a", req3["pending_request"])["status"] == "rejected"
    assert _meet_gate(app, "branch_a", name, n=80) is None
    assert _meet_gate(app, "branch_a", name, n=120)["pending_request"]


def test_regression_report(org):
    app, c, tok, _ = org
    h = _auth(tok["reviewer"])
    name = next(s["skill"] for s in c.get("/api/tenants/branch_a/skills", headers=h).json() if s["status"] == "approved")
    r = c.get(f"/api/tenants/branch_a/skills/{name}/regression", headers=h).json()
    assert r["replay"]["chats"] >= 1 and 0 <= r["replay"]["accuracy"] <= 1 and r["verdict"]
    y = c.get(f"/api/tenants/branch_a/skills/{name}", headers=h).json()["yaml"]
    assert c.put(f"/api/tenants/branch_a/skills/{name}", json={"yaml": y}, headers=h).status_code == 200
    r2 = c.get(f"/api/tenants/branch_a/skills/{name}/regression", headers=h).json()
    assert r2["vs_previous"] and r2["vs_previous"]["chats"] == r2["replay"]["chats"]
    assert r2["verdict"] in ("no regression", "regressed against the previous version") or r2["verdict"].startswith("too few")


def test_audit_filters_and_csv_export(org):
    app, c, tok, people = org
    h = _auth(tok["compliance"])
    r = c.get("/api/tenants/branch_a/audit?kind=import&limit=5", headers=h)
    assert r.status_code == 200 and all(a["kind"] == "import" for a in r.json())
    today = datetime.now().strftime("%Y-%m-%d")
    by = c.get(f"/api/tenants/branch_a/audit?actor_id={people['admin']['id']}&since={today}&until={today}", headers=h).json()
    assert by and all(a["detail"]["actor"]["id"] == people["admin"]["id"] for a in by)
    assert c.get("/api/tenants/branch_a/audit.csv", headers=_auth(tok["reviewer"])).status_code == 403
    r = c.get(f"/api/tenants/branch_a/audit.csv?actor_id={people['admin']['id']}", headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][:4] == ["id", "ts", "tenant", "kind"] and len(rows) > 1
    names = {row[12] for row in rows[1:]}
    assert names == {"'=HYPERLINK(1)"}  # formula-like cells are neutralised for spreadsheets
    last = c.get("/api/tenants/branch_a/audit?kind=audit_export", headers=h).json()[0]
    assert last["detail"]["actor"]["role"] == "compliance"  # the export is itself logged


def test_nbfc_vertical_and_console_demo(tmp_path):
    from kaushal_os.console_demo import build

    app = create_app(str(tmp_path / "k.db"))
    out = build(app.state.gov, app.state.eng, branches=[("nb_one", 3, 700, 420)])
    b = out["branches"][0]
    assert len(b["approved_skills"]) >= 5
    assert len(out["users"]) == 5
    c = TestClient(app)
    assert c.post("/api/console/demo-setup").status_code == 409  # only once
    tok = c.post("/api/auth/sso/stub-login", json={"email": "kiran.compliance@sahyog.example"}).json()["token"]
    skills = c.get("/api/tenants/nb_one/skills", headers=_auth(tok)).json()
    assert any(s["sensitive"] for s in skills if s["status"] == "approved")
    reqs = c.get("/api/tenants/nb_one/promotions", headers=_auth(tok)).json()
    assert reqs and all(r["steps"] for r in reqs)
    sim = [a for a in c.get("/api/tenants/nb_one/audit?kind=owner_action&limit=5", headers=_auth(tok)).json()]
    assert sim and sim[0]["detail"]["actor"].get("simulated") is True
    d = c.get("/api/tenants/nb_one/dashboard", headers=_auth(tok)).json()
    assert d["mode"] == "enterprise" and d["serving"]["messages"] == 420
