from fastapi.testclient import TestClient

from kaushal_os.api import create_app


def test_api_end_to_end(tmp_path):
    c = TestClient(create_app(str(tmp_path / "k.db")))
    assert c.get("/").status_code == 200
    r = c.post("/api/tenants/shop/demo-seed", json={"vertical": "coaching", "conversations": 500})
    assert r.status_code == 200 and r.json()["proposals"] >= 4
    skills = c.get("/api/tenants/shop/skills").json()
    name = skills[0]["skill"]
    assert c.post(f"/api/tenants/shop/skills/{name}/approve").status_code == 200
    msg = c.post("/api/tenants/shop/messages", json={"text": skills[0]["example"], "customer_name": "Asha"}).json()
    assert msg["skill"] == name and msg["action"] == "shadow"
    inbox = c.get("/api/tenants/shop/inbox").json()
    assert inbox and inbox[0]["id"] == msg["draft_id"]
    sent = c.post(f"/api/tenants/shop/drafts/{msg['draft_id']}/send", json={}).json()
    assert sent["outcome"] in ("would_accept", "would_reject")
    assert c.get("/api/tenants/shop/audit").json()
    assert c.post("/api/validate", json={"yaml": "skill: x"}).json()["ok"] is False
    assert c.get("/api/schema").json()["title"] == "Kaushal Skill"
    assert c.get("/api/tenants/shop/skills/does_not_exist").status_code == 404
