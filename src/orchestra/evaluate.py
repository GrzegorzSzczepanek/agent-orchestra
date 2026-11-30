"""`evaluate`: run the same plan with different workers and compare pass rate, tokens, cost and time.

Each worker runs the plan `repeat` times, sequentially, always as the implementer (no escalation, hard tasks not
forced to the strong model). When `holdout` is set (a command without shell, hidden tests the workers never see as
their gate), it runs on a detached temporary worktree of the integration branch after each run.
"""

from __future__ import annotations

import asyncio
import shlex
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from .config import Config
from .ledger import agent_cost_usd
from .plan import Plan
from .scheduler import Executor, RunOptions, run_plan
from .store import EventStore
from .worktree import GitError, git, run, safe_env


@dataclass
class EvalRow:
    worker: str
    repeat: int
    done: int
    total: int
    attempts: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    seconds: float
    branch: str
    holdout: bool | None = None


async def _holdout_passed(config: Config, repo: Path, branch: str, command: str, timeout: float) -> bool:
    """Run the holdout command on a detached worktree of the integration branch; the worktree is always removed."""
    path = repo / ".orchestra" / "worktrees" / f"holdout-{uuid.uuid4().hex[:6]}"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        await git(["worktree", "add", "--detach", str(path), branch], repo)
    except GitError:
        return False
    try:
        try:
            code, _, _ = await run(shlex.split(command), path, timeout=timeout,
                                   env=safe_env(config.test_env_passthrough))
            return code == 0
        except (FileNotFoundError, asyncio.TimeoutError):
            return False
    finally:
        try:
            await git(["worktree", "remove", "--force", str(path)], repo)
        except GitError:
            pass


async def evaluate(plan: Plan, config: Config, repo: str | Path, store: EventStore, workers: list[str], *,
                   repeat: int = 1, holdout: str = "", options: RunOptions | None = None,
                   executor: Executor | None = None) -> list[EvalRow]:
    """One row per worker and repeat: the plan is run sequentially, worker outermost, repeat innermost."""
    repo = Path(repo).resolve()
    rows: list[EvalRow] = []
    for worker in workers:
        for rep in range(1, repeat + 1):
            opts = replace(options or RunOptions(), worker=worker, escalate=False, hard_to_strong=False)
            start = time.monotonic()
            report = await run_plan(plan, config, repo, store, opts, executor=executor)
            seconds = time.monotonic() - start
            outcomes = list(report.outcomes.values())
            attempts = [a for o in outcomes for a in o.attempts]
            cost = sum(a.cost_usd if a.cost_usd > 0 else agent_cost_usd(config, a.worker, a.tokens_in, a.tokens_out)
                       for a in attempts)
            holdout_ok = None
            if holdout.strip():
                holdout_ok = await _holdout_passed(config, repo, report.integration_branch, holdout, opts.timeout_s)
            rows.append(EvalRow(worker, rep,
                                sum(1 for o in outcomes if o.status == "done"), len(outcomes),
                                len(attempts),
                                sum(a.tokens_in for a in attempts), sum(a.tokens_out for a in attempts),
                                cost, seconds, report.integration_branch, holdout_ok))
    return rows


def format_rows(rows: list[EvalRow]) -> str:
    """One line per worker: runs, pass rate, holdout, and per-run averages of attempts, tokens, cost and seconds."""
    lines = ["worker runs pass holdout attempts tok_in tok_out usd seconds"]
    workers = list(dict.fromkeys(r.worker for r in rows))
    for worker in workers:
        rs = [r for r in rows if r.worker == worker]
        runs = len(rs)
        done, total = sum(r.done for r in rs), sum(r.total for r in rs)
        passed = f"{int(100 * done / total)}%" if total else "-"
        hs = [r for r in rs if r.holdout is not None]
        holdout = f"{sum(1 for r in hs if r.holdout)}/{len(hs)}" if hs else "-"

        def avg(field) -> float:
            return sum(getattr(r, field) for r in rs) / runs

        lines.append(f"{worker} {runs} {passed} {holdout} {avg('attempts'):.1f} {int(avg('tokens_in'))} "
                     f"{int(avg('tokens_out'))} {avg('cost_usd'):.4f} {int(avg('seconds'))}")
    return "\n".join(lines)
