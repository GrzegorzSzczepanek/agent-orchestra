from pathlib import Path

from fastmcp import Client

from orchestra.controller import Controller
from orchestra.mcp_server import build_server
from orchestra.store import EventStore
from orchestra.tui import OrchestraApp
from test_orchestration_ux import tdict
from test_tui import store  # noqa: F401  (fixture)
from orchestra.config import Config

MESSAGE = "orchestra code changed since start, restart it"


class Stale:
    def __init__(self, text):
        self.text = text

    def stale_message(self):
        return self.text


async def run_plan_result(repo: Path):
    server = build_server(config=Config(agents={}, roles={}), repo=repo)
    async with Client(server) as client:
        started = (await client.call_tool("run_plan", {"goal": "g", "tasks": [tdict("a")]})).data
        await client.call_tool("run_status", {"run_id": started["run_id"], "wait_s": 30})
    return started


async def test_run_plan_warns_when_the_server_is_stale(git_repo: Path, monkeypatch):
    monkeypatch.setattr("orchestra.mcp_server.RUNNING", Stale(MESSAGE))
    assert (await run_plan_result(git_repo))["warning"] == MESSAGE


async def test_run_plan_has_no_warning_when_fresh(git_repo: Path, monkeypatch):
    monkeypatch.setattr("orchestra.mcp_server.RUNNING", Stale(""))
    assert "warning" not in await run_plan_result(git_repo)


async def test_tui_shows_and_hides_the_warning(store: EventStore, monkeypatch):  # noqa: F811
    state = Stale("")
    monkeypatch.setattr("orchestra.tui.RUNNING", state)
    app = OrchestraApp(store, Controller(store, []), poll_s=0.05)
    async with app.run_test(size=(140, 36)) as pilot:
        bar = app.query_one("#stalebar")
        assert not bar.display
        state.text = MESSAGE
        app.check_code()
        await pilot.pause()
        assert bar.display and MESSAGE in str(bar.render())
        state.text = ""
        app.check_code()
        assert not bar.display
