import json
from datetime import datetime

import pytest

from kaushal_os.executor import ToolPolicyError
from kaushal_os.synth import order_status_of


def first_ok_draft(e, name):
    return e.store.skill(e.tenant, name)


def test_order_status_routes_drafts_and_uses_tool(engine):
    r = engine.handle("bhai mera order kab aayega? KO-12345", customer_names=["Priya"])
    assert r["skill"] == "order_status" and r["path"] == "small"
    assert r["action"] == "shadow"  # every skill starts in shadow
    assert "KO-12345" in r["draft"] and order_status_of("KO-12345") in r["draft"]
    assert r["draft_for_owner"].startswith(("Hi Priya", "Priya", "Hello Priya", "नमस्ते Priya"))
    stored = engine.store.q("SELECT message, draft FROM drafts WHERE id=?", (r["draft_id"],))[0]
    assert "Priya" not in stored["draft"]


def test_missing_order_id_asks_for_it(engine):
    r = engine.handle("where is my order?")
    assert r["skill"] == "order_status"
    assert "{order_id}" not in r["draft"] and "KO-" in r["draft"]


def test_pii_is_masked_before_storage(engine):
    r = engine.handle("cod available? call me on 9876543210 or a.b@gmail.com")
    row = engine.store.q("SELECT message FROM drafts WHERE id=?", (r["draft_id"],))[0]
    assert "9876543210" not in row["message"] and "gmail" not in row["message"]


def test_angry_customer_is_escalated(engine):
    r = engine.handle("WORST SERVICE!!! where is my order KO-1234, I will go to consumer court")
    assert r["action"] == "escalated"


def test_unrelated_question_goes_to_owner(engine):
    r = engine.handle("can you recommend a good bollywood movie for tonight")
    assert r["action"] == "unknown" and r["skill"] is None


def test_forbidden_tool_is_blocked(engine):
    sk = engine.store.skill(engine.tenant, "order_status")
    with pytest.raises(ToolPolicyError):
        engine.executor.call(sk, "issue_refund", "KO-1")
    with pytest.raises(ToolPolicyError):
        engine.executor.call(sk, "send_message", "hi")  # needs approval
    assert engine.executor.call(sk, "get_order_status", "KO-1") in ("packed", "shipped", "out for delivery",
                                                                     "delivered")


def climb(e, text, n):
    out = []
    for _ in range(n):
        r = e.handle(text)
        if r["action"] in ("shadow", "draft", "approve"):
            out.append(e.owner_act(r["draft_id"], None if r["action"] != "shadow" else r["draft"]))
    return out


def test_trust_ladder_promotes_and_complaint_demotes(fast_engine):
    e = fast_engine
    climb(e, "what are the shipping charges?", 20)
    h = e.store.head(e.tenant, "shipping_charges")
    assert h["rung"] == 3
    r = e.handle("what are the shipping charges?", ts=datetime(2026, 11, 2, 12, 0))
    assert r["action"] == "auto_sent"
    assert e.channel.sent, "auto replies go out through the channel"
    night = e.handle("what are the shipping charges?", ts=datetime(2026, 11, 2, 23, 30))
    assert night["action"] == "approve", "outside auto hours a rung-3 skill asks first"
    e.complaint(r["draft_id"])
    assert e.store.head(e.tenant, "shipping_charges")["rung"] == 2


def test_sensitive_skill_never_passes_rung_2(fast_engine):
    e = fast_engine
    sens = [h["name"] for h in e.store.heads(e.tenant, "approved") if e.store.skill(e.tenant, h["name"]).is_sensitive]
    assert sens
    name = sens[0]
    text = e.store.memory(e.tenant, name)[0].message
    climb(e, text, 40)
    assert e.store.head(e.tenant, name)["rung"] == 2


def correct(e, text, wrong, right, n):
    res = []
    for _ in range(n):
        r = e.handle(text)
        res.append(e.owner_act(r["draft_id"], r["draft_for_owner"].replace(wrong, right)))
    return res


def test_one_correction_is_not_a_rule_three_are_and_replay_blocks_price_change(engine):
    e = engine
    text = "what are the shipping charges?"
    out = correct(e, text, "499", "599", 2)
    assert all(o["diff"] is None for o in out), "no rule from one or two corrections"
    third = correct(e, text, "499", "599", 1)[0]["diff"]
    assert third and third["status"] in ("blocked", "needs_owner")
    assert third["replay_after"] < third["replay_before"] or third["replay_n"] < 5
    v_before = e.store.head(e.tenant, "shipping_charges")["version"]
    e.override_diff(third["diff_id"])
    sk = e.store.skill(e.tenant, "shipping_charges")
    assert sk.version != v_before and "599" in e.handle(text)["draft"]
    assert e.store.q("SELECT COUNT(*) c FROM history WHERE stale=1")[0]["c"] > 0
    e.rollback("shipping_charges", v_before)
    assert "499" in e.handle(text)["draft"]


def test_make_this_a_rule_creates_a_diff_from_one_edit(engine):
    e = engine
    r = e.handle("is cash on delivery available?")
    out = e.owner_act(r["draft_id"], r["draft_for_owner"] + " Thank you for shopping with us!", make_rule=True)
    assert out["diff"] is not None and out["diff"]["skill"] == r["skill"]


def test_misrouted_answer_does_not_teach_the_skill(engine):
    e = engine
    for _ in range(4):
        r = e.handle("is cash on delivery available?")
        o = e.owner_act(r["draft_id"], "Hi, our Diwali gift hampers start at Rs 899, see chaipatti.in/diwali")
        assert o["diff"] is None
    assert e.store.q("SELECT COUNT(*) c FROM unknowns WHERE owner_reply LIKE '%diwali%'")[0]["c"] == 4


def test_marketplace_skill_arrives_at_rung_0(engine):
    y = open("examples/marketplace_courier_delay.yaml", encoding="utf-8").read().replace("trust_rung: 0",
                                                                                          "trust_rung: 3")
    sk = engine.import_marketplace(y)
    assert sk.trust_rung == 0 and sk.origin == "marketplace"
    assert engine.store.head(engine.tenant, sk.skill)["status"] == "proposed"


def test_replay_and_audit_log(engine):
    rep = engine.replay_all()
    assert rep["frozen_chats"] == 200 and rep["accuracy_on_answered"] >= 0.8
    engine.handle("delivery time to pune?")
    row = engine.store.q("SELECT * FROM audit WHERE kind='reply' ORDER BY id DESC LIMIT 1")[0]
    detail = json.loads(row["detail"])
    assert row["skill"] and row["version"] and row["confidence"] is not None and detail["evidence"]


def test_skill_report(engine):
    rep = engine.skill_report()
    assert rep["top_questions"][0]["chats"] >= rep["top_questions"][-1]["chats"]
    assert 0 < rep["covered_share"] <= 1


def test_owner_reply_with_first_name_is_masked(engine):
    r = engine.handle("Hello, COD option for Bhopal? - Farhan Khan??", customer_names=["Farhan"])
    engine.owner_act(r["draft_id"], "Hello Farhan! Cash on delivery is available")
    row = engine.store.q("SELECT message, final FROM drafts WHERE id=?", (r["draft_id"],))[0]
    assert "Farhan" not in row["message"] + row["final"] and "Khan" not in row["message"]
