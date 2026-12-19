import json

from kaushal_os.channels import parse_whatsapp_export, threads_from_jsonl
from kaushal_os.miner import mine
from kaushal_os.skill_spec import validate

ANDROID = """12/03/2026, 10:15 am - Priya (9876543210): where is my order KO-2231
12/03/2026, 10:20 am - Chai Patti Co.: Hi Priya, it is shipped.
continued on a second line
13/03/2026, 11:00 pm - Rahul: cod hai kya?
13/03/2026, 11:05 pm - Chai Patti Co.: Haan COD available hai.
"""
IOS = """[12/03/26, 10:15:32 AM] Priya: where is my order
[12/03/26, 10:20:01 AM] Shop: Please share the order ID.
"""


def test_parse_android_export_masks_and_groups():
    th = parse_whatsapp_export(ANDROID, "Chai Patti Co.")
    assert len(th) == 2
    ask, reply = th[0].first_exchange()
    assert "KO-2231" in ask and "9876543210" not in ask
    assert reply.startswith("Hi <NAME>") and "second line" in reply


def test_parse_ios_export():
    th = parse_whatsapp_export(IOS, "Shop")
    assert th[0].first_exchange() == ("where is my order", "Please share the order ID.")


def test_miner_finds_skills_with_evidence(history):
    threads = threads_from_jsonl(json.dumps(c.to_dict(), ensure_ascii=False) for c in history)
    res = mine(threads, "t")
    assert len(res.proposals) >= 8
    assert res.metrics["purity"] >= 0.85
    assert res.metrics["coverage_known_intents"] >= 0.8
    assert res.escalation_ids, "angry chats are kept for humans, not mined"
    for p in res.proposals:
        assert validate(p.skill.model_dump(by_alias=True)).ok
        assert p.skill.evidence.learned_from == len(p.memory) > 0
        assert p.skill.trust_rung == 0
    assert any(p.skill.category == "sensitive" for p in res.proposals)
