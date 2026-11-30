"""CLI and MCP wiring of the review council, notifications and `orchestra eval`."""

import sys

from fastmcp import Client

from orchestra import scheduler as sched_mod
from orchestra.cli import build_parser, main
from orchestra.config import AgentConfig, Config
from orchestra.delegate import DelegateResult
from orchestra.mcp_server import build_server
from orchestra.scheduler import RunOptions, Verdict, run_plan
from test_scheduler import CFG, env, good, make_exec, plan_of, task  # noqa: F401  (env is a fixture)


async def test_notify_only_when_enabled(env, monkeypatch):  # noqa: F811
    repo, store = env
    seen = []
    monkeypatch.setattr(sched_mod, "notify", lambda title, body: seen.append((title, body)))
    ex = make_exec(repo, lambda tid, w, n: good(tid))
    await run_plan(plan_of(task("a")), CFG, repo, store, RunOptions(), executor=ex)
    assert seen == []
    rep = await run_plan(plan_of(task("b")), CFG, repo, store, RunOptions(notify=True),
                         executor=make_exec(repo, lambda tid, w, n: good(tid)))
    assert len(seen) == 1 and rep.run_id in seen[0][0] and "1/1" in seen[0][1]


async def test_unresolved_review_is_visible_in_the_report(env):  # noqa: F811
    repo, store = env

    async def reviewer(t, r):
        return Verdict(False, "still wrong")

    rep = await run_plan(plan_of(task("a")), CFG, repo, store, RunOptions(discussion_rounds=1),
                         executor=make_exec(repo, lambda tid, w, n: good(tid)), reviewer=reviewer)
    assert "review remarks unresolved" in rep.render()


def test_run_parser_accepts_council_and_no_notify():
    args = build_parser().parse_args(["run", "p.json", "--council", "claude,vibe", "--no-notify"])
    assert args.council == "claude,vibe" and args.no_notify


def test_unknown_council_member_is_rejected(env, tmp_path, capsys):  # noqa: F811
    repo, _ = env
    plan = tmp_path / "p.json"
    plan.write_text(plan_of(task("a")).model_dump_json())
    assert main(["run", str(plan), "--repo", str(repo), "--council", "nobody"]) == 2
    assert "nobody" in capsys.readouterr().err


def test_council_reviewer_built_from_agent_names(tmp_path):
    from orchestra.agents_io import council_reviewer
    import asyncio

    def agent(name, reply):
        return AgentConfig(name=name, headless=(sys.executable, "-c", f"print({reply!r})", "{task}"))

    cfg = Config(agents={"x": agent("x", "APPROVE"), "y": agent("y", "CHANGES: fix it")}, roles={"reviewer": "x"})
    review = council_reviewer(cfg, ["x", "y"], tmp_path)
    plan_task = plan_of(task("a")).tasks[0]
    verdict = asyncio.run(review(plan_task, DelegateResult(status="ok", diff="+x")))
    assert not verdict.approved and "[y]" in verdict.feedback and "fix it" in verdict.feedback


def test_eval_command_prints_a_table(env, tmp_path, capsys):  # noqa: F811
    repo, _ = env
    plan = tmp_path / "p.json"
    data = plan_of(task("a", test=f"{sys.executable} -c pass", expect_red=False))
    plan.write_text(data.model_dump_json())
    out = tmp_path / "eval.json"
    code = main(["eval", str(plan), "--repo", str(repo), "--worker", "fake", "--repeat", "2", "--out", str(out)])
    text = capsys.readouterr().out
    assert code == 0 and "fake" in text and "pass" in text and out.is_file()
    assert main(["eval", str(plan), "--repo", str(repo), "--worker", "nobody"]) == 2


async def test_mcp_run_plan_accepts_council(env):  # noqa: F811
    repo, _ = env
    async with Client(build_server(CFG, repo)) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert "council" in tools["run_plan"].inputSchema["properties"]
        result = await client.call_tool("run_plan", {"goal": "g", "tasks": [task("a")], "council": ["nobody"]})
        assert result.data["error"] == "config_error" and "nobody" in result.data["message"]
