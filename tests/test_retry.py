"""Retry failed tasks of a finished run: same plan, on top of what already succeeded."""

import pytest

from orchestra.retry import RetryError, retry_plan
from orchestra.scheduler import RunOptions, run_plan
from orchestra.worktree import git
from test_scheduler import CFG, env, good, make_exec, plan_of, task  # noqa: F401  (env is a fixture)

ONCE = RunOptions(max_failures=1, escalate=False)


async def first_run(repo, store):
    plan = plan_of(task("a"), task("b", deps=["a"]), task("c", deps=["b"]))
    ex = make_exec(repo, lambda tid, w, n: good(tid) if tid == "a" else None)
    rep = await run_plan(plan, CFG, repo, store, ONCE, executor=ex)
    assert [o.status for o in rep.outcomes.values()] == ["done", "failed", "blocked"]
    return rep


async def test_retry_selects_unfinished_tasks_and_builds_on_the_old_branch(env):  # noqa: F811
    repo, store = env
    rep = await first_run(repo, store)
    plan, base = retry_plan(store, repo, rep.run_id)
    assert [t.id for t in plan.tasks] == ["b", "c"]
    assert plan.tasks[0].depends_on == [] and plan.tasks[1].depends_on == ["b"]
    assert base == rep.integration_branch
    assert plan.tasks[0].test_cmd and plan.tasks[0].acceptance == ["b works"]  # the full task was stored
    ex = make_exec(repo, lambda tid, w, n: good(tid))
    rep2 = await run_plan(plan, CFG, repo, store, RunOptions(max_failures=1, escalate=False, base=base), executor=ex)
    assert rep2.ok
    files = await git(["ls-tree", "--name-only", rep2.integration_branch], repo)
    assert {"a.py", "b.py", "c.py"} <= set(files.split())


async def test_retry_of_named_tasks_requires_their_failed_dependencies(env):  # noqa: F811
    repo, store = env
    rep = await first_run(repo, store)
    plan, _ = retry_plan(store, repo, rep.run_id, ["b"])
    assert [t.id for t in plan.tasks] == ["b"]
    with pytest.raises(RetryError, match="b"):
        retry_plan(store, repo, rep.run_id, ["c"])


async def test_retry_errors(env):  # noqa: F811
    repo, store = env
    with pytest.raises(RetryError, match="unknown run"):
        retry_plan(store, repo, "nope")
    rep = await first_run(repo, store)
    with pytest.raises(RetryError, match="zzz"):
        retry_plan(store, repo, rep.run_id, ["zzz"])
    with pytest.raises(RetryError, match="done"):
        retry_plan(store, repo, rep.run_id, ["a"])


async def test_cli_retry_unknown_run(env, capsys):  # noqa: F811
    from orchestra.cli import main

    repo, _ = env
    assert main(["retry", "nope", "--repo", str(repo)]) == 1
    assert "unknown run" in capsys.readouterr().err


async def test_mcp_has_retry_tool(env):  # noqa: F811
    from fastmcp import Client

    from orchestra.mcp_server import build_server

    repo, _ = env
    async with Client(build_server(CFG, repo)) as client:
        assert "retry_run" in {t.name for t in await client.list_tools()}
        result = await client.call_tool("retry_run", {"run_id": "nope"})
        assert result.data["error"] == "retry_error"
