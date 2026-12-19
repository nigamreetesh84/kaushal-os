import yaml

from kaushal_os.skill_spec import json_schema, validate

BASE = """
skill: order_status
version: 1.3.0
owner: tenant_4821
trust_rung: 2
language: [en, hi, hinglish]
trigger: {intents: [order_status, where_is_my_order], min_confidence: 0.82}
evidence: {learned_from: 412, coverage: 0.23, holdout_accuracy: 0.94}
instructions:
  - Ask for order ID if missing
  - Look up status with get_order_status
tools:
  allowed: [get_order_status, get_courier_link, create_draft]
  needs_approval: [send_message]
  forbidden: [issue_refund, change_price, promise_delivery_date]
escalate_if:
  - sentiment: angry
  - mentions: [refund, legal, consumer court]
examples:
  - in: "bhai mera order kab aayega? #KO-2231"
    out: "Hi! Order KO-2231 is with the courier ..."
"""


def d(**over):
    data = yaml.safe_load(BASE)
    data.update(over)
    return data


def test_blueprint_example_is_valid():
    rep = validate(BASE)
    assert rep.ok, rep.errors
    assert rep.warnings  # fewer than 3 examples


def test_restricted_tool_cannot_be_allowed():
    data = d(tools={"allowed": ["issue_refund"], "needs_approval": [], "forbidden": []})
    assert not validate(data).ok


def test_sensitive_skill_capped_at_rung_2():
    assert not validate(d(category="sensitive", sensitive_topics=["refund"], trust_rung=3)).ok
    assert validate(d(category="sensitive", sensitive_topics=["refund"], trust_rung=2)).ok


def test_marketplace_must_start_at_rung_0():
    assert not validate(d(origin="marketplace", trust_rung=1)).ok


def test_schema_errors_are_reported():
    rep = validate(d(version="1.3", skill="Bad Name"))
    assert not rep.ok and any("version" in e for e in rep.errors) and any("skill" in e for e in rep.errors)


def test_overlapping_tools_rejected():
    data = d(tools={"allowed": ["create_draft"], "needs_approval": ["create_draft"], "forbidden": []})
    assert not validate(data).ok


def test_unknown_fields_rejected_and_schema_exported():
    assert not validate(d(secret_backdoor=True)).ok
    s = json_schema()
    assert s["title"] == "Kaushal Skill" and "trust_rung" in s["properties"]
