"""Cheap-first router: TF-IDF + logistic regression, nearest-neighbour novelty check, and a
large-model fallback only when the cheap path is unsure."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from sklearn.linear_model import LogisticRegression

from .config import CostModel, RouterConfig
from .embeddings import TfidfEmbedder
from .llm import Candidate, LargeModel, MemoryItem


@dataclass
class Route:
    skill: str | None
    confidence: float
    path: str  # "small" | "large" | "unknown"
    cost_inr: float
    nearest_conv: str | None = None
    candidates: list[tuple[str, float]] = field(default_factory=list)


class Router:
    def __init__(self, cfg: RouterConfig | None = None, cost: CostModel | None = None,
                 large: LargeModel | None = None):
        self.cfg = cfg or RouterConfig()
        self.cost = cost or CostModel()
        self.large = large
        self.emb: TfidfEmbedder | None = None
        self.clf: LogisticRegression | None = None
        self.labels: list[str] = []
        self.convs: list[str] = []
        self.X = None
        self.thresholds: dict[str, float] = {}
        self.candidates: list[Candidate] = []
        self.single: str | None = None

    def fit(self, memories: dict[str, list[MemoryItem]], thresholds: dict[str, float] | None = None,
            titles: dict[str, str] | None = None) -> "Router":
        texts, labels, convs = [], [], []
        for name, items in memories.items():
            for it in items:
                texts.append(it.message)
                labels.append(name)
                convs.append(it.conv_id)
        self.labels, self.convs = labels, convs
        self.thresholds = thresholds or {}
        self.candidates = [Candidate(n, (titles or {}).get(n, n), [i.message for i in items[:5]])
                           for n, items in memories.items()]
        self.clf, self.single, self.emb = None, None, None
        if not texts:
            return self
        self.emb = TfidfEmbedder().fit(texts)
        self.X = self.emb.sparse(texts)
        if len(set(labels)) >= 2:
            self.clf = LogisticRegression(max_iter=2000).fit(self.X, labels)
        else:
            self.single = labels[0]
        if self.large is not None:
            self.large.fit(memories)
        return self

    def route(self, message: str) -> Route:
        cost = self.cost.router_inr
        if self.emb is None:
            return Route(None, 0.0, "unknown", cost)
        v = self.emb.sparse([message])
        sims = (self.X @ v.T).toarray().ravel()
        j = int(np.argmax(sims))
        nn_sim = float(sims[j])
        if self.clf is not None:
            probs = self.clf.predict_proba(v)[0]
            order = np.argsort(-probs)
            top, p_top = self.clf.classes_[order[0]], float(probs[order[0]])
            cands = [(str(self.clf.classes_[k]), round(float(probs[k]), 3)) for k in order[:3]]
        else:
            top, p_top, cands = self.single, 1.0, [(self.single, 1.0)]
        novelty = min(1.0, nn_sim / self.cfg.novelty_similarity)
        conf = p_top * novelty
        thr = self.thresholds.get(top, self.cfg.default_min_confidence)
        if conf >= thr:
            return Route(str(top), round(conf, 3), "small", cost, self.convs[j], cands)
        if self.large is not None:
            cost += self.cost.large_call_inr
            name, lconf = self.large.classify(message, self.candidates)
            if name and lconf >= self.cfg.large_min_confidence:
                return Route(name, round(lconf, 3), "large", cost, None, cands)
        return Route(None, round(conf, 3), "unknown", cost, self.convs[j], cands)
