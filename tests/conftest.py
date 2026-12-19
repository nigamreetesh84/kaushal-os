import json
import warnings
from datetime import datetime

import pytest

from kaushal_os.channels import threads_from_jsonl
from kaushal_os.config import Settings
from kaushal_os.demo import owner_reviews_proposals
from kaushal_os.engine import Engine
from kaushal_os.store import Store
from kaushal_os.synth import Generator

warnings.filterwarnings("ignore", category=FutureWarning)


@pytest.fixture(scope="session")
def history():
    return Generator("d2c", 3).history(1200, datetime(2026, 1, 1))


def build_engine(history, settings=None):
    threads = threads_from_jsonl(json.dumps(c.to_dict(), ensure_ascii=False) for c in history)
    e = Engine("test_shop", Store(), settings or Settings(), seed=1)
    e.import_threads(threads, replay_size=200)
    e.mine()
    owner_reviews_proposals(e, {c.conv_id: c.label for c in history}, [])
    return e


@pytest.fixture()
def engine(history):
    return build_engine(history)


@pytest.fixture()
def fast_engine(history):
    s = Settings()
    s.trust.shadow_min_messages = 5
    s.trust.draft_min_messages = 5
    s.trust.approve_min_messages = 5
    return build_engine(history, s)
