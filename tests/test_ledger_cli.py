from pathlib import Path

from orchestra.cli import main
from orchestra.store import EventStore


def prepare(repo: Path) -> EventStore:
    store = EventStore(repo / ".orchestra" / "events.db")
    for tid, outcome in (("a", "pending"), ("b", "pending"), ("c", "rejected")):
        store.add_event("worker:fake", "task_attempt", {"run_id": "r", "task_id": tid}, tokens_in=10, tokens_out=1)
        store.add_delegation(run_id="r", task_id=tid, outcome=outcome, worker="fake", spec_tokens=5, review_tokens=7,
                             diff_tokens=7)
    return store


def outcomes(store):
    return [(r["task_id"], r["outcome"]) for r in store.delegations()]


def test_add_updates_the_automatic_row(git_repo: Path):
    store = prepare(git_repo)
    assert main(["ledger", "add", "r", "a", "--outcome", "fixed", "--notes-chars", "400", "--repo", str(git_repo)]) == 0
    assert outcomes(store) == [("a", "fixed"), ("b", "pending"), ("c", "rejected")]
    first = store.delegations()[0]
    assert first["spec_tokens"] == 5 and first["review_tokens"] == 107  # notes are added, the estimate is kept


def test_add_without_task_reviews_all_pending_tasks_of_the_run(git_repo: Path, capsys):
    store = prepare(git_repo)
    assert main(["ledger", "add", "r", "--outcome", "accepted", "--repo", str(git_repo)]) == 0
    assert outcomes(store) == [("a", "accepted"), ("b", "accepted"), ("c", "rejected")]
    assert main(["ledger", "add", "r", "--outcome", "accepted", "--repo", str(git_repo)]) == 1
    assert "pending" in capsys.readouterr().err
