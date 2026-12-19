"""Tunable defaults. Every number here is a starting hypothesis, not a validated value."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TrustGates:
    # rung 0 -> 1: shadow drafts compared with what the human actually sent
    shadow_min_messages: int = 50
    shadow_min_acceptance: float = 0.85
    # rung 1 -> 2: drafts sent with no edit or a minor edit
    draft_min_messages: int = 100
    draft_min_ok_rate: float = 0.90
    # rung 2 -> 3: one-tap approvals sent unchanged, zero complaints
    approve_min_messages: int = 200
    approve_min_unchanged_rate: float = 0.95
    # rung 3 audit: rolling sample of auto-sent replies the owner reviews
    audit_window: int = 100
    audit_sample: int = 20
    audit_min_acceptance: float = 0.95
    # rungs a sensitive skill can never pass
    sensitive_max_rung: int = 2


@dataclass
class RouterConfig:
    default_min_confidence: float = 0.60
    large_min_confidence: float = 0.70
    # below this nearest-neighbour similarity the classifier's probability is discounted.
    # Thresholds were picked on a separate synthetic validation sample (seed 999), not the test run.
    novelty_similarity: float = 0.30


@dataclass
class CostModel:
    """Estimated model cost per call, in INR. Assumptions, not measured bills.

    small_call_inr: a Haiku-class / 7-8B-class call (~1.5k input + 200 output tokens).
      At Claude Haiku 5.5 list price ($0.10 / $0.50 per MTok) that is ~$0.00025 = ~Rs 0.02.
    large_call_inr: a frontier call of the same size. At Claude Opus 5.5 list price
      ($4 / $20 per MTok) that is ~$0.010 = ~Rs 0.90 (at Rs 88 per USD).
    router_inr: TF-IDF + logistic regression on a CPU; effectively free.
    """

    router_inr: float = 0.001
    small_call_inr: float = 0.02
    large_call_inr: float = 0.90
    usd_inr: float = 88.0


@dataclass
class MinerConfig:
    svd_dims: int = 96
    min_cluster_size: int = 12
    min_samples: int = 4
    customer_weight: float = 0.6  # share of the clustering vector from the customer text (rest: reply)
    merge_reply_similarity: float = 0.6  # merge fact-less clusters whose replies are this similar
    merge_fact_min_similarity: float = 0.2  # same facts + same language needs at least this reply similarity
    min_cohesion: float = 0.30  # mean similarity of a cluster's questions to their centre
    max_examples_in_yaml: int = 8
    sensitive_share: float = 0.2


@dataclass
class LearningConfig:
    min_similar_corrections: int = 3
    replay_size: int = 200
    replay_tolerance: float = 0.0  # a diff ships only if accuracy does not drop at all
    min_replay_chats: int = 5  # fewer frozen chats than this for a skill: the owner decides


@dataclass
class Settings:
    trust: TrustGates = field(default_factory=TrustGates)
    router: RouterConfig = field(default_factory=RouterConfig)
    cost: CostModel = field(default_factory=CostModel)
    miner: MinerConfig = field(default_factory=MinerConfig)
    learning: LearningConfig = field(default_factory=LearningConfig)
    auto_hours: tuple[int, int] = (9, 21)  # rung 3 may auto-send only in these local hours
