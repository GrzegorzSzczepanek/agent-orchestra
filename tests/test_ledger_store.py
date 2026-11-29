from pathlib import Path

from orchestra.config import AgentConfig, Config
from orchestra.ledger import estimate_tokens, record_task, spec_tokens
from orchestra.plan import PlanTask
from orchestra.store import EventStore

CFG = Config(agents={"w": AgentConfig(name="w", price_in_per_mtok=1.0, price_out_per_mtok=2.0)}, roles={})


def task(**kw) -> PlanTask:
    return PlanTask(**{"id": "a", "description": "d" * 400, "files": ["a.py"], "acceptance": ["e" * 40],
                       "test_cmd": "python3 -m pytest -q tests/test_a.py tests/missing.py", **kw})


def test_spec_tokens_count_description_acceptance_and_test_files(tmp_path: Path):
    (tmp_path / "sub" / "tests").mkdir(parents=True)
    (tmp_path / "sub" / "tests" / "test_a.py").write_text("t" * 800)
    base = estimate_tokens("d" * 400) + estimate_tokens("e" * 40)
    assert spec_tokens(task(), tmp_path) == base  # no such file at the root
    assert spec_tokens(task(cwd="sub"), tmp_path) == base + 200


def test_record_task_writes_one_row_with_worker_totals(tmp_path: Path):
    store = EventStore(tmp_path / "e.db")
    for _ in range(2):
        store.add_event("worker:w", "task_attempt", {"run_id": "r", "task_id": "a"}, tokens_in=1_000_000, tokens_out=500_000)
    record_task(store, CFG, tmp_path, "r", task(), outcome="pending", diff="x" * 4000)
    [row] = store.delegations()
    assert (row["run_id"], row["task_id"], row["worker"], row["outcome"]) == ("r", "a", "w", "pending")
    assert (row["worker_tokens_in"], row["worker_tokens_out"]) == (2_000_000, 1_000_000)
    assert row["worker_usd"] == 4.0
    assert row["diff_tokens"] == 1000 and row["review_tokens"] == 1000 and row["spec_tokens"] > 0


def test_task_without_attempts_is_not_recorded(tmp_path: Path):
    store = EventStore(tmp_path / "e.db")
    record_task(store, CFG, tmp_path, "r", task(), outcome="rejected", diff="")
    assert store.delegations() == []


def test_review_updates_the_existing_row_only(tmp_path: Path):
    store = EventStore(tmp_path / "e.db")
    store.add_delegation(run_id="r", task_id="a", outcome="pending", spec_tokens=5, review_tokens=7, note="")
    assert store.review_delegation("r", "a", "fixed", review_tokens=99, note="renamed") is True
    [row] = store.delegations()
    assert (row["outcome"], row["spec_tokens"], row["review_tokens"], row["note"]) == ("fixed", 5, 99, "renamed")
    assert store.review_delegation("r", "other", "fixed") is False
    assert len(store.delegations()) == 1
