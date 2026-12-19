"""Skill Miner: cluster past conversations by intent and propose evidence-backed skills.

Steps: first exchange of each thread -> drop angry chats (those always go to a human) ->
embed customer text -> HDBSCAN -> merge clusters whose owner replies say the same thing
(this is how Devanagari, Hinglish and English versions of one question find each other) ->
for each cluster write a skill YAML with evidence counts, coverage and router hold-out accuracy.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import numpy as np
from sklearn.cluster import HDBSCAN
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import adjusted_rand_score
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import normalize as l2norm

from .channels import Thread
from .config import MinerConfig
from .embeddings import TfidfEmbedder
from .llm import MemoryItem
from .skill_spec import ChangeLogEntry, Evidence, EscalateRule, Example, Skill, Tools, Trigger
from .slots import slotify, slots_in
from .text import (ESCALATION_MENTIONS, HINGLISH_MARKERS, detect_language, facts, for_embedding, is_angry,
                   sensitive_topics, tokens)

STOP = set("""a an the is are am was were be to of in on for at by with and or it this that my me i you your
we our us do does did can could will would should please pls hi hello hey sir madam team good morning
thanks thank ok okay any what when where how why which who there here have has had not no yes get got
from want need still yet some one also just know tell about than then so as if but its ordid urltok 0
ji bhaiya namaste mam asap""".split()) | HINGLISH_MARKERS

GENERIC_FORBIDDEN = ["issue_refund", "change_price", "promise_delivery_date"]


@dataclass
class ProposedSkill:
    skill: Skill
    memory: list[MemoryItem]
    member_ids: list[str]


@dataclass
class MiningResult:
    proposals: list[ProposedSkill]
    noise_ids: list[str]
    escalation_ids: list[str]
    total_pairs: int
    metrics: dict = field(default_factory=dict)


def _name_terms(cluster_texts: list[list[str]], idx: int) -> list[str]:
    df = Counter()
    for toks in cluster_texts:
        df.update(set(toks))
    tf = Counter(cluster_texts[idx])
    n = len(cluster_texts)
    scored = {t: c * math.log(1 + n / df[t]) for t, c in tf.items()
              if t.isascii() and t.isalpha() and len(t) > 2 and t not in STOP}
    return [t for t, _ in sorted(scored.items(), key=lambda kv: -kv[1])[:4]]


def _instructions(templates: list[str], langs: Counter, top_facts: list[str]) -> list[str]:
    ins = []
    with_oid = sum("{order_id}" in t for t in templates)
    if with_oid and with_oid < len(templates):
        ins.append("If the order ID is missing, ask for it before answering")
    if any("{order_status}" in t for t in templates):
        ins.append("Look up the order status with get_order_status; never guess it")
    if sum("{customer_name}" in t for t in templates) >= len(templates) / 2:
        ins.append("Greet the customer by name")
    for f in top_facts:
        kind, val = f.split(":", 1)
        if kind == "num":
            ins.append(f"State the figure {val} exactly as the owner does")
        elif kind == "url":
            ins.append(f"Share the link {val}")
    ins.append("Reply in the customer's language (" + ", ".join(sorted(langs)) + ")")
    ins.append("Hand over to the owner if the customer is angry or the question is outside this skill")
    return ins


def mine(threads: list[Thread], tenant: str, cfg: MinerConfig | None = None, seed: int = 0) -> MiningResult:
    cfg = cfg or MinerConfig()
    pairs, escalations = [], []
    for th in threads:
        ex = th.first_exchange()
        if not ex:
            continue
        cust, rep = ex
        if is_angry(cust):
            escalations.append(th.conv_id)
            continue
        pairs.append((th.conv_id, cust, rep, detect_language(cust), th.label))
    if len(pairs) < cfg.min_cluster_size * 2:
        return MiningResult([], [p[0] for p in pairs], escalations, len(pairs))

    custs = [p[1] for p in pairs]
    templates = [slotify(p[1], p[2]) for p in pairs]
    emb = TfidfEmbedder(cfg.svd_dims, seed).fit(custs)
    X = emb.dense(custs)
    # Cluster on what the customer asked AND how the owner answered: in history the owner's
    # answer is the best label we have for what the question meant.
    rep_emb = TfidfEmbedder(cfg.svd_dims, seed).fit(templates)
    R = rep_emb.dense(templates)
    F = l2norm(np.hstack([X * cfg.customer_weight, R * (1 - cfg.customer_weight)]))
    labels = HDBSCAN(min_cluster_size=cfg.min_cluster_size, min_samples=cfg.min_samples,
                     metric="euclidean", copy=True).fit_predict(F)

    # --- merge clusters whose replies carry the same meaning --------------------------------
    # Same checkable facts (prices, links, slots) = same answer, even across scripts/languages.
    cids = sorted(set(labels) - {-1})
    cent, sig, lang = {}, {}, {}
    for c in cids:
        m = labels == c
        v = R[m].mean(axis=0)
        cent[c] = v / (np.linalg.norm(v) or 1.0)
        fc = Counter(f for t in np.array(templates, dtype=object)[m] for f in facts(t)
                     if f != "slot:{customer_name}")
        sig[c] = frozenset(f for f, n in fc.items() if n >= 0.5 * m.sum())
        lang[c] = Counter(pairs[i][3] for i in np.where(m)[0]).most_common(1)[0][0]
    parent = {c: c for c in cids}

    def find(c):
        while parent[c] != c:
            parent[c] = parent[parent[c]]
            c = parent[c]
        return c

    for i, a in enumerate(cids):
        for b in cids[i + 1:]:
            cos = float(cent[a] @ cent[b])
            same_facts = bool(sig[a]) and sig[a] == sig[b]
            if (same_facts and (cos >= cfg.merge_fact_min_similarity or lang[a] != lang[b])) or \
                    (not sig[a] and not sig[b] and cos >= cfg.merge_reply_similarity):
                parent[find(a)] = find(b)
    merged = np.array([find(l) if l != -1 else -1 for l in labels])

    # drop clusters whose questions have little in common (owner replies alone glued them)
    for c in sorted(set(merged) - {-1}):
        m = merged == c
        v = X[m].mean(axis=0)
        cohesion = float((X[m] @ (v / (np.linalg.norm(v) or 1.0))).mean())
        if cohesion < cfg.min_cohesion:
            merged[m] = -1
    final_ids = sorted(set(merged) - {-1})
    remap = {c: i for i, c in enumerate(final_ids)}
    y = np.array([remap.get(c, -1) for c in merged])

    # --- router hold-out accuracy per cluster ----------------------------------------------
    holdout: dict[int, float] = {}
    idx = np.where(y >= 0)[0]
    if len(final_ids) >= 2 and len(idx) >= 20:
        counts = Counter(y[idx])
        strat = y[idx] if min(counts.values()) >= 2 else None
        tr, te = train_test_split(idx, test_size=0.2, random_state=seed, stratify=strat)
        Xs = emb.sparse(custs)
        clf = LogisticRegression(max_iter=2000).fit(Xs[tr], y[tr])
        pred = clf.predict(Xs[te])
        for c in set(y[te]):
            mask = y[te] == c
            holdout[c] = float((pred[mask] == c).mean())

    # --- build skills ----------------------------------------------------------------------
    cluster_tokens = [[t for i in np.where(y == c)[0] for t in tokens(for_embedding(custs[i]))]
                      for c in range(len(final_ids))]
    proposals, used_names = [], set()
    total = len(pairs)
    for c in range(len(final_ids)):
        members = np.where(y == c)[0]
        terms = _name_terms(cluster_tokens, c)
        base = "_".join(terms[:2]) or f"skill_{c}"
        name = re.sub(r"[^a-z0-9_]", "", base.lower())[:40] or f"skill_{c}"
        if not re.match(r"^[a-z]", name):
            name = f"s_{name}"
        while name in used_names or len(name) < 3:
            name = f"{name}_{c}"
        used_names.add(name)
        langs = Counter(pairs[i][3] for i in members)
        tmpls = [templates[i] for i in members]
        # answer consistency: share of chats where the owner gave the cluster's usual answer
        rc = R[members].mean(axis=0)
        rc = rc / (np.linalg.norm(rc) or 1.0)
        # A skill may have a few legitimate answer shapes (with / without an order ID), so any
        # facts pattern used in at least 20% of the chats counts as a usual answer.
        sig_counts = Counter(facts(t) for t in tmpls)
        usual = {sg for sg, k in sig_counts.items() if k >= 0.2 * len(members)}
        consistent = sum(1 for i in members if facts(templates[i]) in usual and float(R[i] @ rc) >= 0.3)
        consistency = round(consistent / len(members), 3)
        fc = Counter(f for t in tmpls for f in facts(t) if not f.startswith("slot:"))
        top_facts = [f for f, n in fc.most_common() if n >= 0.4 * len(members)][:4]
        text_blob = " ".join(custs[i] + " " + pairs[i][2] for i in members)
        topic_hits = Counter()
        for i in members:
            topic_hits.update(sensitive_topics(custs[i] + " " + pairs[i][2]))
        topics = sorted(t for t, n in topic_hits.items() if n >= cfg.sensitive_share * len(members))
        sensitive = bool(topics)
        uses_status = any("{order_status}" in t for t in tmpls)
        allowed = ["create_draft"] + (["get_order_status"] if uses_status else [])
        # examples: closest to centroid, spread across languages and slot variants
        centroid = X[members].mean(axis=0)
        order = members[np.argsort(-(X[members] @ centroid))]
        examples, seen = [], set()
        for i in order:
            key = (pairs[i][3], frozenset(slots_in(templates[i])))
            if key in seen:
                continue
            seen.add(key)
            examples.append(Example(**{"in": custs[i], "out": templates[i]}))
            if len(examples) >= cfg.max_examples_in_yaml:
                break
        for i in order:
            if len(examples) >= min(3, len(members)):
                break
            if all(e.in_ != custs[i] for e in examples):
                examples.append(Example(**{"in": custs[i], "out": templates[i]}))
        escalate = [EscalateRule(sentiment="angry")]
        mentions = list(ESCALATION_MENTIONS) + ([] if "refund" in topics else ["refund"])
        escalate.append(EscalateRule(mentions=mentions))
        skill = Skill(
            skill=name, title=" / ".join(terms[:3]) or name, owner=tenant, origin="mined", trust_rung=0,
            category="sensitive" if sensitive else "general", sensitive_topics=topics,
            language=sorted(langs), trigger=Trigger(intents=[name], min_confidence=0.6),
            evidence=Evidence(learned_from=len(members), coverage=round(len(members) / total, 4),
                              holdout_accuracy=round(holdout[c], 3) if c in holdout else None,
                              answer_consistency=consistency,
                              sample_conversation_ids=[pairs[i][0] for i in order[:10]]),
            instructions=_instructions(tmpls, langs, top_facts),
            tools=Tools(allowed=allowed, needs_approval=["send_message"],
                        forbidden=GENERIC_FORBIDDEN + (["make_payment"] if "payment" in topics else [])),
            escalate_if=escalate, examples=examples,
            changelog=[ChangeLogEntry(version="0.1.0", note=f"mined from {len(members)} conversations")],
        )
        memory = [MemoryItem(pairs[i][0], custs[i], templates[i], pairs[i][3]) for i in members]
        proposals.append(ProposedSkill(skill, memory, [pairs[i][0] for i in members]))
    proposals.sort(key=lambda p: -p.skill.evidence.learned_from)

    result = MiningResult(proposals, [pairs[i][0] for i in np.where(y < 0)[0]], escalations, total)
    if all(p[4] for p in pairs):
        result.metrics = mining_metrics(pairs, y)
    return result


def mining_metrics(pairs: list, y: np.ndarray) -> dict:
    """Compare clusters with the synthetic ground-truth intents (only possible on synthetic data)."""
    truth = [p[4]["intent"] for p in pairs]
    clustered = y >= 0
    purity_hits = 0
    majority: dict[int, str] = {}
    for c in set(y[clustered]):
        lab = Counter(t for t, yy in zip(truth, y) if yy == c)
        majority[c], n = lab.most_common(1)[0]
        purity_hits += n
    per_intent = defaultdict(lambda: [0, 0])
    for t, yy in zip(truth, y):
        per_intent[t][1] += 1
        if yy >= 0 and majority.get(yy) == t:
            per_intent[t][0] += 1
    fragments = Counter(majority.values())
    known = [i for i, t in enumerate(truth) if t != "long_tail"]
    long_tail = [i for i, t in enumerate(truth) if t == "long_tail"]
    return {
        "pairs": len(pairs),
        "clusters": int(len(set(y[clustered]))),
        "coverage_clustered": round(float(clustered.mean()), 4),
        "coverage_known_intents": round(float(np.mean([y[i] >= 0 for i in known])), 4) if known else None,
        "long_tail_left_unclustered": round(float(np.mean([y[i] < 0 for i in long_tail])), 4) if long_tail else None,
        "purity": round(purity_hits / max(1, clustered.sum()), 4),
        "adjusted_rand_index": round(float(adjusted_rand_score(
            [truth[i] for i in np.where(clustered)[0]], y[clustered])), 4),
        "intents_found": sorted(set(majority.values())),
        "intents_missed": sorted(set(truth) - set(majority.values()) - {"long_tail"}),
        "clusters_per_intent": dict(sorted(fragments.items())),
        "intent_recall": {k: round(v[0] / v[1], 3) for k, v in sorted(per_intent.items())},
    }
