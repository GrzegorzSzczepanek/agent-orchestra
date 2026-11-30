"""Retry the unfinished tasks of a finished run on top of its integration branch.

The scheduler records the full plan in the run_start event (tasks_full), so a retry can rebuild
the plan with only the tasks that did not end as done, drop dependencies on done tasks and start
the new integration worktree from the previous integration branch.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .plan import Plan, PlanTask
from .store import EventStore


class RetryError(ValueError):
    """The run cannot be retried (unknown, already done, missing data or the integration branch is gone)."""


def retry_plan(store: EventStore, repo: str | Path, run_id: str,
               task_ids: list[str] | None = None) -> tuple[Plan, str]:
    """Builds a plan with the unfinished tasks of run_id and the base to build on.

    task_ids=None retries every task whose status is not done (in plan order). Dependencies on done
    tasks are removed from depends_on. Returns (plan, base) where base is the run's integration branch.
    """
    events = store.events(agent="scheduler", limit=10_000_000)
    start = None
    statuses: dict[str, str] = {}
    for e in events:
        if e.payload.get("run_id") != run_id:
            continue
        if e.kind == "run_start":
            start = e
        elif e.kind == "task_end":
            statuses[e.payload["task_id"]] = e.payload.get("status", "")
    if start is None:
        raise RetryError(f"unknown run: {run_id}")
    tasks_full = start.payload.get("tasks_full")
    if not tasks_full:
        raise RetryError(f"run {run_id} was recorded without tasks_full, nothing to retry from")
    tasks = [PlanTask.model_validate(t) for t in tasks_full]
    by_id = {t.id: t for t in tasks}

    if task_ids:
        for tid in task_ids:
            if tid not in by_id:
                raise RetryError(f"task {tid!r} is not in run {run_id} (tasks: {', '.join(by_id)})")
            if statuses.get(tid) == "done":
                raise RetryError(f"task {tid!r} is already done in run {run_id}")
        selected = {t.id for t in tasks if t.id in set(task_ids)}
        for tid in selected:
            for dep in by_id[tid].depends_on:
                if statuses.get(dep) != "done" and dep not in selected:
                    raise RetryError(f"task {tid!r} depends on {dep!r}, which is not done and not selected "
                                     f"(select it too or retry the whole run)")
    else:
        selected = {t.id for t in tasks if statuses.get(t.id) != "done"}
    if not selected:
        raise RetryError(f"nothing to retry in run {run_id}: every task is done")

    plan = Plan(goal=start.payload.get("goal") or f"Retry of run {run_id}",
                tasks=[t.model_copy(update={"depends_on": [d for d in t.depends_on if statuses.get(d) != "done"]})
                       for t in tasks if t.id in selected])
    base = start.payload.get("integration_branch", "")
    probe = subprocess.run(["git", "rev-parse", "--verify", base], cwd=repo, capture_output=True, text=True)
    if probe.returncode != 0:
        raise RetryError(f"integration branch {base!r} of run {run_id} is gone from the repo "
                         f"({(probe.stderr or probe.stdout).strip()})")
    return plan, base
