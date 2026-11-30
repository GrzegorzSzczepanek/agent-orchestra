"""`evaluate`: run the same plan with different workers and compare pass rate, tokens, cost and time."""

import sys

from orchestra.config import Config
from orchestra.delegate import DelegateResult
from orchestra.evaluate import EvalRow, evaluate, format_rows
from orchestra.store import EventStore
from test_scheduler import CFG, good, plan_of, task  # noqa: F401
from orchestra.delegate import delegate


def executor(repo):
    async def ex(t, prompt, worker, base):
        files = good(t.id) if worker == "good" else {}
        res = await delegate(CFG, repo, prompt, test_cmd=t.test_cmd, worker="fake", fake_files=files, base=base)
        res.usage = {"tokens_in": 100, "tokens_out": 10, "cache_read": 40}
        return res

    return ex


async def test_one_row_per_worker_and_repeat(git_repo):
    rows = await evaluate(plan_of(task("a")), CFG, git_repo, EventStore(":memory:"), ["good", "bad"], repeat=2,
                          executor=executor(git_repo))
    assert [(r.worker, r.repeat) for r in rows] == [("good", 1), ("good", 2), ("bad", 1), ("bad", 2)]
    ok, bad = rows[0], rows[2]
    assert (ok.done, ok.total, ok.attempts, ok.tokens_in, ok.tokens_out) == (1, 1, 1, 100, 10)
    assert (bad.done, bad.attempts, bad.tokens_in) == (0, 2, 200)  # two attempts, never escalated
    assert ok.seconds > 0 and ok.branch.startswith("orchestra/run-") and ok.holdout is None


async def test_holdout_runs_on_the_integration_branch_and_cleans_up(git_repo):
    check = f"{sys.executable} -c \"import a; assert a.VALUE == 'a'\""
    rows = await evaluate(plan_of(task("a")), CFG, git_repo, EventStore(":memory:"), ["good", "bad"],
                          holdout=check, executor=executor(git_repo))
    assert [r.holdout for r in rows] == [True, False]
    left = list((git_repo / ".orchestra" / "worktrees").iterdir())
    assert left == []


def test_format_rows_groups_by_worker():
    rows = [EvalRow("m", 1, done=1, total=2, attempts=3, tokens_in=1000, tokens_out=10, cost_usd=0.5, seconds=10,
                    branch="b", holdout=True),
            EvalRow("m", 2, done=2, total=2, attempts=2, tokens_in=3000, tokens_out=30, cost_usd=1.5, seconds=30,
                    branch="c", holdout=False)]
    text = format_rows(rows)
    line = next(ln for ln in text.splitlines() if ln.startswith("m "))
    assert "75%" in line and "1/2" in line and "2000" in line and "1.0000" in line and "20" in line
    assert "pass" in text.splitlines()[0] and "holdout" in text.splitlines()[0]
