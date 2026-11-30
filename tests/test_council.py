"""Review council: several reviewers judge the same diff independently (no debate), remarks are merged."""

import asyncio

import pytest

from orchestra.council import make_council_reviewer
from orchestra.delegate import DelegateResult
from orchestra.plan import PlanTask
from orchestra.scheduler import Verdict

TASK = PlanTask(id="t", description="d", acceptance=["x"], test_cmd="true")


def member(approved, feedback="", delay=0.0, log=None, name=""):
    async def review(task, result):
        if log is not None:
            log.append(f"start {name}")
        await asyncio.sleep(delay)
        if log is not None:
            log.append(f"end {name}")
        if isinstance(approved, Exception):
            raise approved
        return Verdict(approved, feedback)

    return review


async def run(members, **kw):
    return await make_council_reviewer(members, **kw)(TASK, DelegateResult(status="ok", diff="+x"))


async def test_all_approve():
    assert (await run({"a": member(True), "b": member(True)})).approved


async def test_remarks_are_merged_and_labelled_in_member_order():
    v = await run({"a": member(False, "bug one", delay=0.02), "b": member(True), "c": member(False, "bug two")})
    assert not v.approved
    assert v.feedback.index("[a]") < v.feedback.index("bug one") < v.feedback.index("[c]") < v.feedback.index("bug two")
    assert "[b]" not in v.feedback and "2 of 3" in v.feedback


async def test_members_run_concurrently_and_independently():
    log: list[str] = []
    await run({"a": member(True, delay=0.02, log=log, name="a"), "b": member(True, delay=0.02, log=log, name="b")})
    assert log[:2] == ["start a", "start b"]


async def test_a_failing_member_is_ignored():
    v = await run({"a": member(RuntimeError("quota")), "b": member(True)})
    assert v.approved


async def test_all_members_failing_raises():
    with pytest.raises(RuntimeError, match="quota"):
        await run({"a": member(RuntimeError("quota"))})


async def test_on_verdict_reports_every_member():
    seen = []
    await run({"a": member(False, "x"), "b": member(RuntimeError("down"))},
              on_verdict=lambda name, verdict, error: seen.append((name, verdict and verdict.approved, error)))
    assert sorted(seen) == [("a", False, ""), ("b", None, "down")]


def test_empty_council_is_rejected():
    with pytest.raises(ValueError):
        make_council_reviewer({})


async def test_reviewers_never_run_inside_the_main_checkout(git_repo):
    """Reviewer CLIs may auto approve writes (vibe, cmd --yolo), so they get a throwaway directory."""
    import sys

    from orchestra.agents_io import council_reviewer, headless_ask
    from orchestra.config import AgentConfig, Config

    script = "import os,pathlib; pathlib.Path('touched').write_text('x'); print('APPROVE ' + os.getcwd() + ' APPROVE')"
    cfg = Config(agents={"x": AgentConfig(name="x", headless=(sys.executable, "-c", script, "{task}"))},
                 roles={"reviewer": "x", "planner": "x"})
    assert (await council_reviewer(cfg, ["x"], git_repo)(TASK, DelegateResult(status="ok", diff="+x"))).approved
    reply = await headless_ask(cfg, "reviewer", git_repo)("p")
    assert str(git_repo.resolve()) not in reply and not (git_repo / "touched").exists()
    # the planner still reads the repository
    assert str(git_repo.resolve()) in await headless_ask(cfg, "planner", git_repo)("p")
