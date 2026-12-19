"""End-to-end run on synthetic data, with a simulated owner. Produces results/metrics.json and
results/REPORT.md. Every number in those files comes from this run; all data is synthetic.

Where a human decision is needed (approve, merge, rename, edit a draft, review an audit sample),
a simulated owner decides. It uses the synthetic ground truth to stand in for human judgement;
that is the main way these numbers flatter reality.
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from collections import Counter, defaultdict
from datetime import datetime

from . import __version__
from .channels import parse_whatsapp_export, threads_from_jsonl
from .config import Settings
from .engine import Engine
from .pii import leaked_pii, mask
from .skill_spec import validate, write_schema
from .store import Store
from .synth import FIRST_NAMES, LAST_NAMES, Conversation, Generator, to_whatsapp_export
from .text import facts, token_f1


def _jsonl(convs: list[Conversation]) -> list[str]:
    return [json.dumps(c.to_dict(), ensure_ascii=False) for c in convs]


class SimOwner:
    """Simulated owner. Judges drafts against the replies this owner would actually accept."""

    def __init__(self, seed: int = 1):
        self.rng = random.Random(seed)

    def acceptable(self, conv: Conversation) -> list[str]:
        return [mask(a, [conv.customer_name]).text for a in conv.acceptable_replies]

    def judge(self, conv: Conversation, draft: str) -> tuple[str, str | None]:
        """Return (verdict, text to send). verdict: unchanged | minor | major."""
        acc = self.acceptable(conv)
        best = max(acc, key=lambda a: token_f1(draft, a))
        f1 = token_f1(draft, best)
        if facts(draft) == facts(best) and f1 >= 0.6:
            return "unchanged", None
        raw = [a for a in conv.acceptable_replies]
        if facts(draft) == facts(best) and f1 >= 0.3:
            return "minor", raw[acc.index(best)]
        return "major", self.rng.choice(raw)

    def own_reply(self, conv: Conversation) -> str:
        return conv.turns[1]["text"]


def _truth_by_skill(engine: Engine, labels: dict[str, dict]) -> dict[str, str]:
    out = {}
    for h in engine.store.heads(engine.tenant):
        mem = engine.store.memory(engine.tenant, h["name"])
        c = Counter(labels.get(m.conv_id, {}).get("intent", "?") for m in mem)
        out[h["name"]] = c.most_common(1)[0][0] if c else "?"
    return out


def owner_reviews_proposals(engine: Engine, labels: dict[str, dict], log: list) -> dict:
    """Simulated owner: merges proposals that are the same question, rejects the misc pile,
    renames the rest in their own words, approves those with consistent answers."""
    truth = _truth_by_skill(engine, labels)
    proposed = [h["name"] for h in engine.store.heads(engine.tenant, "proposed")]
    by_intent = defaultdict(list)
    for n in proposed:
        by_intent[truth[n]].append(n)
    actions = {"merged": [], "rejected": [], "approved": [], "renamed": []}
    for intent, names in by_intent.items():
        names.sort(key=lambda n: -engine.store.skill(engine.tenant, n).evidence.learned_from)
        if intent in ("long_tail", "?"):
            for n in names:
                engine.reject(n)
                actions["rejected"].append(n)
            continue
        keep = names[0]
        for other in names[1:]:
            engine.merge(keep, other)
            actions["merged"].append(f"{other} -> {keep}")
        if keep != intent and not engine.store.head(engine.tenant, intent):
            engine.rename(keep, intent)
            actions["renamed"].append(f"{keep} -> {intent}")
            keep = intent
        sk = engine.store.skill(engine.tenant, keep)
        if (sk.evidence.answer_consistency or 0) >= 0.5:
            engine.approve(keep)
            actions["approved"].append(keep)
        else:
            engine.reject(keep)
            actions["rejected"].append(keep)
    log.append({"step": "owner_review", **actions})
    return actions


def run_live(engine: Engine, owner: SimOwner, live: list[Conversation], hist_labels: dict, report: dict,
             unknown_every: int = 250, policy_change: tuple[str, str] | None = None) -> None:
    truth = _truth_by_skill(engine, hist_labels)
    routed = correct = known_total = known_unknown = 0
    tail_total = tail_unknown = esc_should = esc_hit = esc_false = esc_topic = 0
    timeline, diffs, complaints, audits, new_skills = [], [], [], [], []
    for i, conv in enumerate(live):
        msg = conv.turns[0]["text"]
        lab = conv.label
        r = engine.handle(msg, customer=conv.customer_phone, customer_names=[conv.customer_name],
                          ts=datetime.fromisoformat(conv.ts), conv_id=conv.conv_id)
        # --- measurements against synthetic truth
        if lab["should_escalate"]:
            esc_should += 1
            esc_hit += r["action"] == "escalated"
        elif r["action"] == "escalated":
            if r["reason"] == "angry":
                esc_false += 1
            else:
                esc_topic += 1
        if lab["intent"] in ("long_tail",):
            tail_total += 1
            tail_unknown += r["skill"] is None
        elif not lab["should_escalate"]:
            known_total += 1
            if r["skill"]:
                routed += 1
                correct += truth.get(r["skill"], r["skill"]) == lab["intent"] or r["skill"] == lab["intent"]
            else:
                known_unknown += 1
        # --- simulated owner
        if r["action"] in ("draft", "approve"):
            verdict, text = owner.judge(conv, r["draft"])
            out = engine.owner_act(r["draft_id"], text, customer=conv.customer_phone)
        elif r["action"] in ("shadow", "escalated", "unknown"):
            out = engine.owner_act(r["draft_id"], owner.own_reply(conv), customer=conv.customer_phone)
        else:  # auto_sent
            verdict, _ = owner.judge(conv, r["draft"])
            out = None
            if verdict == "major" and owner.rng.random() < 0.5:
                c = engine.complaint(r["draft_id"], "customer says the answer was wrong")
                complaints.append({"i": i, "skill": r["skill"], **c})
        if out and out.get("promotion"):
            timeline.append({"i": i, **out["promotion"]})
        if out and out.get("diff"):
            d = out["diff"]
            diffs.append({"i": i, **d})
            if d["status"] in ("blocked", "needs_owner") and policy_change and \
                    f"{policy_change[0]} -> {policy_change[1]}" in d["description"]:
                # the owner knows they changed this policy, so they confirm the blocked diff
                engine.override_diff(d["diff_id"])
                diffs.append({"i": i, "diff_id": d["diff_id"], "status": "overridden by owner as policy change"})
            elif d["status"] in ("blocked", "needs_owner"):
                diffs.append({"i": i, "diff_id": d["diff_id"], "status": "left blocked by owner"})
        # rung-3 audits: the owner reviews a sample once enough auto replies pile up
        for h in engine.store.heads(engine.tenant, "approved"):
            sample = engine.audit_sample(h["name"])
            if sample:
                convs = {c.conv_id: c for c in live[: i + 1]}
                rows = engine.store.q(f"SELECT id, conv_id FROM drafts WHERE id IN "
                                      f"({','.join(str(s['id']) for s in sample)})")
                verdicts = {}
                for s, row in zip(sample, rows):
                    c = convs.get(row["conv_id"])
                    verdicts[s["id"]] = c is not None and owner.judge(c, s["draft"])[0] != "major"
                res = engine.audit_review(h["name"], verdicts)
                audits.append({"i": i, "skill": h["name"], "acceptance": round(sum(verdicts.values()) /
                                                                               max(1, len(verdicts)), 3),
                               "demoted": bool(res)})
        if (i + 1) % unknown_every == 0:
            props = engine.mine_unknowns()
            for p in props:
                c = Counter(lab_by_msg.get(m.message, "?") for m in engine.store.memory(engine.tenant, p.skill))
                major = c.most_common(1)[0][0]
                existing = engine.store.head(engine.tenant, major)
                if existing and existing["status"] == "approved":
                    engine.merge(major, p.skill)  # same question the shop already has a skill for
                    new_skills.append({"i": i, "skill": p.skill, "learned_from": p.evidence.learned_from,
                                       "decision": f"merged into {major}"})
                elif major not in ("long_tail", "?") and (p.evidence.answer_consistency or 0) >= 0.5:
                    name = major if not existing else p.skill
                    if name != p.skill:
                        engine.rename(p.skill, name)
                    engine.approve(name)
                    new_skills.append({"i": i, "skill": name, "learned_from": p.evidence.learned_from,
                                       "decision": "approved"})
                else:
                    engine.reject(p.skill)
                    why = "mixed one-off questions" if major in ("long_tail", "?") else \
                        f"owner's answers were inconsistent ({p.evidence.answer_consistency})"
                    new_skills.append({"i": i, "skill": p.skill, "learned_from": p.evidence.learned_from,
                                       "decision": f"rejected ({why}; mostly {major})"})
            truth = {**truth, **{h["name"]: h["name"] for h in engine.store.heads(engine.tenant)
                                 if h["name"] not in truth}}
    report["live"] = {
        "messages": len(live),
        "routing_accuracy_on_routed_known_intents": round(correct / max(1, routed), 4),
        "known_intent_messages_routed": round(routed / max(1, known_total), 4),
        "known_intent_messages_left_to_owner": round(known_unknown / max(1, known_total), 4),
        "one_off_questions_left_to_owner": round(tail_unknown / max(1, tail_total), 4),
        "angry_messages": esc_should, "angry_escalated": round(esc_hit / max(1, esc_should), 4),
        "calm_messages_flagged_angry": esc_false,
        "escalated_by_topic_rule": esc_topic,
        "rung_changes": timeline, "diffs": diffs, "complaints": complaints, "audits": audits,
        "skills_from_unknowns": new_skills,
    }


lab_by_msg: dict[str, str] = {}


def run(out_dir: str = "results", seed: int = 7, history_n: int = 2400, live_n: int = 3000,
        coaching_n: int = 900, db_path: str | None = None) -> dict:
    if db_path and os.path.exists(db_path):
        os.remove(db_path)
    t0 = time.time()
    os.makedirs(os.path.join(out_dir, "skills"), exist_ok=True)
    report: dict = {"version": __version__, "seed": seed, "data": "synthetic", "llm": "offline",
                    "generated_at": datetime.now().isoformat(timespec="seconds")}
    log: list = []
    settings = Settings()
    write_schema(os.path.join(out_dir, "kaushal_skill.schema.json"))

    # ---------------------------------------------------------------- data --------------------
    gen = Generator("d2c", seed)
    history = gen.history(history_n, datetime(2026, 1, 1), days=270)
    export_txt = to_whatsapp_export(history[:300], "Chai Patti Co.")
    with open(os.path.join(out_dir, "sample_whatsapp_export.txt"), "w", encoding="utf-8") as f:
        f.write(export_txt)
    parsed = parse_whatsapp_export(export_txt, "Chai Patti Co.")
    raw_phones = {c.customer_phone for c in history[:300]}
    leaks_export = sum(1 for th in parsed for m in th.messages for p in raw_phones if p in m.text)
    report["whatsapp_export_parse"] = {"conversations_written": 300, "threads_parsed": len(parsed),
                                       "raw_phone_numbers_left_after_masking": leaks_export}

    threads = threads_from_jsonl(_jsonl(history))
    hist_labels = {c.conv_id: c.label for c in history}
    for c in history:
        lab_by_msg[threads_from_jsonl([json.dumps(c.to_dict(), ensure_ascii=False)])[0].first_exchange()[0]] = \
            c.label["intent"]

    store = Store(db_path or ":memory:")
    eng = Engine("chai_patti", store, settings, seed=seed)
    report["import"] = eng.import_threads(threads)

    # ---------------------------------------------------------------- mining ------------------
    t = time.time()
    res = eng.mine()
    report["mining"] = {"seconds": round(time.time() - t, 2), "proposals": len(res.proposals),
                        "pairs_mined": res.total_pairs, "angry_chats_kept_for_humans": len(res.escalation_ids),
                        **res.metrics,
                        "proposed_skills": [{"skill": p.skill.skill, "learned_from": p.skill.evidence.learned_from,
                                             "coverage": p.skill.evidence.coverage,
                                             "answer_consistency": p.skill.evidence.answer_consistency,
                                             "holdout_accuracy": p.skill.evidence.holdout_accuracy,
                                             "category": p.skill.category, "languages": p.skill.language}
                                            for p in res.proposals]}
    bad = [p.skill.skill for p in res.proposals
           if not validate(p.skill.model_dump(by_alias=True)).ok]
    report["mining"]["proposals_failing_validation"] = bad

    # ---------------------------------------------------------------- owner review ------------
    report["owner_review"] = owner_reviews_proposals(eng, hist_labels, log)
    report["replay_before_live"] = eng.replay_all()
    report["skill_report"] = eng.skill_report()

    # ---------------------------------------------------------------- live traffic ------------
    owner = SimOwner(seed)
    live_gen = Generator("d2c", seed + 100)
    live = live_gen.live(live_n, datetime(2026, 10, 1), policy_change_at=live_n * 2 // 5,
                         new_policy={"free_above": 599}, new_intent_at=live_n // 4)
    for c in live:
        lab_by_msg[mask(c.turns[0]["text"], [c.customer_name]).text] = c.label["intent"]
    t = time.time()
    run_live(eng, owner, live, hist_labels, report, policy_change=("499", "599"))
    report["live"]["seconds"] = round(time.time() - t, 1)
    report["live"]["cost_and_paths"] = eng.metrics()
    report["replay_after_live"] = eng.replay_all()

    # ---------------------------------------------------------------- rollback + marketplace --
    rollback = {}
    for h in eng.store.heads(eng.tenant, "approved"):
        vers = eng.store.versions(eng.tenant, h["name"])
        if len(vers) >= 2:
            cur, prev = h["version"], vers[-2]["version"]
            eng.rollback(h["name"], prev)
            after_rb = eng.store.head(eng.tenant, h["name"])["version"]
            eng.rollback(h["name"], cur)
            rollback = {"skill": h["name"], "rolled_back_to": after_rb, "then_restored": cur}
            break
    report["rollback_check"] = rollback
    mkt_path = os.path.join(os.path.dirname(__file__), "..", "examples", "marketplace_courier_delay.yaml")
    if os.path.exists(mkt_path):
        sk = eng.import_marketplace(open(mkt_path, encoding="utf-8").read())
        report["marketplace_import"] = {"skill": sk.skill, "rung": sk.trust_rung, "status": "proposed",
                                        "origin": sk.origin}

    # ---------------------------------------------------------------- final state -------------
    final = []
    for h in eng.store.heads(eng.tenant):
        sk = eng.store.skill(eng.tenant, h["name"])
        final.append({"skill": h["name"], "status": h["status"], "version": h["version"], "rung": h["rung"],
                      "sensitive": sk.is_sensitive})
        if h["status"] in ("approved", "proposed"):
            with open(os.path.join(out_dir, "skills", f"{h['name']}.yaml"), "w", encoding="utf-8") as f:
                f.write(sk.to_yaml())
    report["final_skills"] = sorted(final, key=lambda x: x["skill"])

    # PII check that does not reuse the masker's own patterns: look for the real phone numbers
    # and names the generator used, anywhere in the database.
    dump = "\n".join(str(tuple(r)) for tbl in ("history", "drafts", "memory", "skills", "corrections",
                                               "unknowns", "audit")
                     for r in store.q(f"SELECT * FROM {tbl}"))
    phones = {c.customer_phone for c in history + live}
    low = dump.lower()
    full_hits = sorted({f"{a} {b}" for a in FIRST_NAMES for b in LAST_NAMES if f"{a} {b}".lower() in low})
    first_hits = sorted({a for a in FIRST_NAMES if re.search(rf"\b{a}\b", dump)})
    report["pii_check"] = {
        "raw_customer_phone_numbers_found_in_db": sum(1 for p in phones if p in dump),
        "phone_numbers_checked": len(phones),
        "full_names_found_in_db": len(full_hits),
        "full_name_combinations_checked": len(FIRST_NAMES) * len(LAST_NAMES),
        "first_names_found_in_db": first_hits,
        "regex_pii_hits_in_db": len(leaked_pii(dump)),
    }

    # ---------------------------------------------------------------- second vertical ---------
    cg = Generator("coaching", seed + 1)
    ch = cg.history(coaching_n, datetime(2026, 1, 1))
    ce = Engine("vidya_classes", Store(), settings, seed=seed)
    ce.import_threads(threads_from_jsonl(_jsonl(ch)), replay_size=150)
    cres = ce.mine()
    owner_reviews_proposals(ce, {c.conv_id: c.label for c in ch}, [])
    report["second_vertical_coaching"] = {"pairs": cres.total_pairs, "proposals": len(cres.proposals),
                                          **{k: cres.metrics.get(k) for k in
                                             ("purity", "coverage_known_intents", "intents_found",
                                              "intents_missed", "adjusted_rand_index")},
                                          "replay": ce.replay_all()}
    report["seconds_total"] = round(time.time() - t0, 1)
    with open(os.path.join(out_dir, "metrics.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False, default=str)
    with open(os.path.join(out_dir, "REPORT.md"), "w", encoding="utf-8") as f:
        f.write(render_report(report))
    return report


def render_report(r: dict) -> str:
    m, lv, cp = r["mining"], r["live"], r["live"]["cost_and_paths"]
    rb, ra = r["replay_before_live"], r["replay_after_live"]
    cv = r["second_vertical_coaching"]
    lines = [
        "# Kaushal OS prototype: measured results",
        "",
        f"All data is synthetic (generated by `kaushal_os/synth.py`, seed {r['seed']}). The model path is "
        "offline: no LLM API was called. A simulated owner stands in for human decisions and uses the "
        "synthetic ground truth to do so, which makes these numbers better than a real shop would see. "
        "Model costs are estimates from list prices (see `config.CostModel`), not bills.",
        "",
        "## Skill mining (Chai Patti Co., D2C tea brand)",
        "",
        f"- History: {r['import']['threads']} conversations; {r['import']['frozen_for_replay']} frozen for "
        f"replay and never mined; {m['pairs_mined']} mined, {m['angry_chats_kept_for_humans']} angry chats "
        "set aside for humans.",
        f"- Proposals: {m['proposals']} skills in {m['seconds']} s. Coverage of known question types: "
        f"{m.get('coverage_known_intents')}; cluster purity {m.get('purity')}; adjusted Rand index "
        f"{m.get('adjusted_rand_index')}.",
        f"- Question types found: {', '.join(m.get('intents_found', []))}. Missed as separate skills: "
        f"{', '.join(m.get('intents_missed', [])) or 'none'}.",
        f"- One-off questions left unclustered (good): {m.get('long_tail_left_unclustered')}.",
        f"- Simulated owner: merged {len(r['owner_review']['merged'])}, rejected "
        f"{len(r['owner_review']['rejected'])}, approved {len(r['owner_review']['approved'])}.",
        "",
        "## Replay on frozen past chats",
        "",
        f"- Before live traffic: answered {rb['answered']} of {rb['frozen_chats']} ({rb['answered_share']}), "
        f"accuracy on answered {rb['accuracy_on_answered']} (same facts as the owner's real reply and "
        f"overlapping wording); escalated {rb['escalated']}, left to owner {rb['unknown']}.",
        f"- After live traffic and learned diffs: answered {ra['answered']} of {ra['frozen_chats']}, accuracy "
        f"{ra['accuracy_on_answered']}. Frozen chats are fewer if a policy-change diff marked old chats stale.",
        "",
        f"## Live traffic simulation ({lv['messages']} messages)",
        "",
        f"- Routing accuracy on routed messages of known types: {lv['routing_accuracy_on_routed_known_intents']}.",
        f"- Known-type messages routed to a skill: {lv['known_intent_messages_routed']}; left to the owner: "
        f"{lv['known_intent_messages_left_to_owner']}.",
        f"- One-off questions correctly left to the owner: {lv['one_off_questions_left_to_owner']}.",
        f"- Angry messages escalated: {lv['angry_escalated']} (share) of {lv['angry_messages']}; calm messages "
        f"wrongly flagged angry: {lv['calm_messages_flagged_angry']}; escalated by the refund/legal topic rule: "
        f"{lv['escalated_by_topic_rule']}.",
        f"- Large-model share: {cp['large_model_share']}; large or unknown (owner gets a suggestion): "
        f"{cp['large_or_unknown_share']}.",
        f"- Estimated model cost: Rs {cp['model_cost_inr_per_chat']} per chat (target under Rs 0.20). "
        f"Total Rs {cp['model_cost_inr_total']}.",
        f"- Actions: {cp['actions']}.",
        "",
        "### Trust ladder",
        "",
    ]
    for t in lv["rung_changes"]:
        lines.append(f"- message {t['i']}: {t['skill']} rung {t['from']} -> {t['to']} ({t['reason']})")
    for c in lv["complaints"]:
        lines.append(f"- message {c['i']}: complaint on {c['skill']}, demoted to rung {c.get('to')}")
    for a in lv["audits"]:
        lines.append(f"- message {a['i']}: audit of {a['skill']} acceptance {a['acceptance']}"
                     f"{', demoted' if a['demoted'] else ''}")
    lines += ["", "### Learning from owner edits", ""]
    for d in lv["diffs"]:
        if "description" in d:
            lines.append(f"- message {d['i']}: diff {d['diff_id']} on {d['skill']}: {d['description']}; replay "
                         f"{d['replay_before']} -> {d['replay_after']} on {d['replay_n']} chats: **{d['status']}**")
        else:
            lines.append(f"- diff {d['diff_id']}: {d['status']}")
    if not lv["diffs"]:
        lines.append("- no diffs proposed")
    lines += ["", "### New skills from unmatched messages", ""]
    for s in lv["skills_from_unknowns"]:
        lines.append(f"- message {s['i']}: {s['skill']} ({s.get('learned_from', '?')} chats): {s['decision']}")
    if not lv["skills_from_unknowns"]:
        lines.append("- none")
    lines += ["", "### Final skills", "", "| skill | status | version | rung | sensitive |", "|---|---|---|---|---|"]
    for s in r["final_skills"]:
        lines.append(f"| {s['skill']} | {s['status']} | {s['version']} | {s['rung']} | {s['sensitive']} |")
    pc = r["pii_check"]
    lines += [
        "", "## Privacy check", "",
        f"- Real customer phone numbers found in the database: {pc['raw_customer_phone_numbers_found_in_db']} "
        f"of {pc['phone_numbers_checked']} checked. Customer full names found: {pc['full_names_found_in_db']} "
        f"(all {pc['full_name_combinations_checked']} first+last combinations searched). First names found as "
        f"words: {', '.join(pc['first_names_found_in_db']) or 'none'}. Regex PII hits: {pc['regex_pii_hits_in_db']}.",
        f"- WhatsApp export round trip: {r['whatsapp_export_parse']['threads_parsed']} threads parsed from "
        f"{r['whatsapp_export_parse']['conversations_written']} conversations; raw phone numbers left: "
        f"{r['whatsapp_export_parse']['raw_phone_numbers_left_after_masking']}.",
        "", "## Second vertical (Vidya Classes, coaching institute)", "",
        f"- {cv['pairs']} chats mined into {cv['proposals']} proposals; purity {cv['purity']}, coverage "
        f"{cv['coverage_known_intents']}; missed: {', '.join(cv['intents_missed'] or []) or 'none'}.",
        f"- Replay: answered {cv['replay']['answered']} of {cv['replay']['frozen_chats']}, accuracy "
        f"{cv['replay']['accuracy_on_answered']}.",
        "", f"Rollback check: {r.get('rollback_check') or 'no skill had two versions'}. "
        f"Marketplace import: {r.get('marketplace_import', 'not run')}.",
        "", f"Total run time {r['seconds_total']} s.", "",
    ]
    return "\n".join(lines)
