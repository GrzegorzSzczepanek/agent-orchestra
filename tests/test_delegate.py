import sys
from pathlib import Path

from fastmcp import Client

from orchestra.config import AgentConfig, Config
from orchestra.delegate import delegate, parse_command_code_output
from orchestra.mcp_server import build_server

FIX = {"app.py": "def add(a, b):\n    return a + b\n"}
TEST = "test_app.py"
TEST_SRC = "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"


def cfg(**agents: AgentConfig) -> Config:
    return Config(agents=agents, roles={"implementer": "fake"})


async def test_fake_worker_ok(git_repo: Path):
    files = {**FIX, TEST: TEST_SRC}
    res = await delegate(cfg(), git_repo, "fix add", worker="fake", fake_files=files,
                         test_cmd=f"{sys.executable} -m pytest -q {TEST}", keep_worktree=False)
    assert res.status == "ok", res
    assert res.test_exit_code == 0
    assert "+    return a + b" in res.diff and "test_app.py" in res.diff
    assert not Path(res.worktree).exists()
    # base repo untouched
    assert "a - b" in (git_repo / "app.py").read_text()


async def test_fake_worker_tests_fail(git_repo: Path):
    res = await delegate(cfg(), git_repo, "do nothing", worker="fake",
                         fake_files={TEST: TEST_SRC}, test_cmd=f"{sys.executable} -m pytest -q {TEST}")
    assert res.status == "tests_failed"
    assert res.test_exit_code != 0
    assert "assert" in res.error  # the test output tail is surfaced, not an empty error
    assert Path(res.worktree).exists()  # keep_worktree is True by default


async def test_fake_path_traversal_blocked(git_repo: Path):
    res = await delegate(cfg(), git_repo, "x", worker="fake", fake_files={"../evil.txt": "x"})
    assert res.status == "worker_failed" and "outside the worktree" in res.error


async def test_missing_binary(git_repo: Path):
    c = cfg(ghost=AgentConfig(name="ghost", headless=("definitely-not-installed", "{task}")))
    res = await delegate(c, git_repo, "x", worker="ghost")
    assert res.status == "worker_not_found"


async def test_headless_worker_script_parses_cmd_json(git_repo: Path, tmp_path: Path):
    script = tmp_path / "cmdlike.py"
    result = {"type": "result", "subtype": "success", "usage": {"inputTokens": 10, "outputTokens": 5},
              "durationMs": 1, "finalText": "done"}
    script.write_text(
        "import sys, json\n"
        "open('app.py','w').write('def add(a, b):\\n    return a + b\\n')\n"
        "print(json.dumps({'type':'event','x':1}))\n"
        f"print(json.dumps({result!r}))\n"
    )
    c = cfg(cmdlike=AgentConfig(name="cmdlike", headless=(sys.executable, str(script), "{task}")))
    res = await delegate(c, git_repo, "fix", worker="cmdlike")
    assert res.status == "ok"
    assert res.worker_text == "done"
    assert res.usage["tokens_in"] == 10 and res.usage["tokens_out"] == 5
    assert "+    return a + b" in res.diff


async def test_worker_nonzero_exit(git_repo: Path, tmp_path: Path):
    script = tmp_path / "bad.py"
    script.write_text("import sys; sys.exit(2)\n")
    c = cfg(bad=AgentConfig(name="bad", headless=(sys.executable, str(script))))
    res = await delegate(c, git_repo, "x", worker="bad")
    assert res.status == "worker_failed" and res.worker_exit_code == 2


async def test_vibe_turn_limit_is_not_auth_failed(git_repo: Path, tmp_path: Path):
    script = tmp_path / "vibe_like.py"
    script.write_text("import sys; print('Stopped: turn_limit', file=sys.stderr); sys.exit(3)\n")
    c = cfg(vibe=AgentConfig(name="vibe", headless=(sys.executable, str(script))))
    res = await delegate(c, git_repo, "x", worker="vibe")
    assert res.status == "max_turns" and res.worker_exit_code == 3


def test_parse_ignores_garbage():
    text, usage, sub = parse_command_code_output("not json\n{broken\n")
    assert usage == {} and sub == ""


async def test_mcp_tool_end_to_end(git_repo: Path):
    server = build_server(config=cfg(), repo=git_repo)
    async with Client(server) as client:
        tools = await client.list_tools()
        assert sorted(t.name for t in tools) == ["delegate", "list_agents", "post_message", "read_inbox", "retry_run", "run_plan", "run_status"]
        r = await client.call_tool("delegate", {
            "prompt": "fix", "worker": "fake", "fake_files": {**FIX, TEST: TEST_SRC},
            "test_cmd": f"{sys.executable} -m pytest -q {TEST}", "keep_worktree": False,
        })
        data = r.data
        assert data["status"] == "ok" and data["test_exit_code"] == 0
    # delegation goes to the shared log (visible in the TUI)
    from orchestra.store import EventStore

    evs = EventStore(git_repo / ".orchestra" / "events.db").events(agent="worker:fake")
    assert [e.kind for e in evs] == ["delegate"] and evs[0].payload["status"] == "ok"


async def test_mcp_stdio_subprocess(git_repo: Path):
    """A real server over stdio: this is how it registers in Claude Code."""
    from fastmcp.client.transports import StdioTransport

    root = Path(__file__).resolve().parent.parent
    transport = StdioTransport(
        command=sys.executable, args=["-m", "orchestra.mcp_server"],
        env={"ORCHESTRA_CONFIG": str(root / "agents.toml"), "ORCHESTRA_REPO": str(git_repo)},
    )
    async with Client(transport) as client:
        r = await client.call_tool("delegate", {
            "prompt": "fix", "worker": "fake", "fake_files": FIX, "keep_worktree": False})
        assert r.data["status"] == "ok" and "+    return a + b" in r.data["diff"]


async def test_mcp_messages(git_repo: Path):
    server = build_server(config=cfg(), repo=git_repo)
    async with Client(server) as client:
        mid = (await client.call_tool("post_message", {"from_agent": "p", "to_agent": "i", "body": "hi"})).data
        inbox = (await client.call_tool("read_inbox", {"agent": "i"})).data
        assert mid == 1 and inbox[0]["body"] == "hi" and inbox[0]["from_agent"] == "p"


async def test_stalled_worker_is_killed_and_reported(git_repo: Path):
    """A worker that prints nothing is killed by the idle watchdog long before the hard timeout."""
    from orchestra.config import AgentConfig

    slow = AgentConfig(name="slow", headless=(sys.executable, "-c", "import time; time.sleep(60)", "{task}"),
                       streams_output=True)
    res = await delegate(cfg(slow=slow), git_repo, "x", worker="slow", timeout_s=120, idle_timeout_s=1.5)
    assert res.status == "timeout" and "stalled" in res.error


async def test_agent_without_streaming_is_not_killed_for_silence(git_repo: Path):
    """`vibe --output json` and `claude -p` print only at the end: silence is normal for them."""
    from orchestra.config import AgentConfig

    quiet = AgentConfig(name="quiet", headless=(sys.executable, "-c", "import time; time.sleep(3)", "{task}"))
    res = await delegate(cfg(quiet=quiet), git_repo, "x", worker="quiet", timeout_s=60, idle_timeout_s=1)
    assert res.status == "ok", res.error
