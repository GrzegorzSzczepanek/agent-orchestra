import sys

from textual.app import App
from textual.widgets import Button, Checkbox, Select

from orchestra.config import AgentConfig, Config
from orchestra.tui import RolesScreen


def cfg() -> Config:
    names = ("claude", "codex", "antigravity", "opencode", "commandcode", "vibe-low", "vibe")
    agents = {n: AgentConfig(name=n, headless=(sys.executable, "{task}")) for n in names}
    c = Config(agents=agents, roles={"planner": "claude", "reviewer": "claude", "implementer": "commandcode"})
    c.worker_pool = ("claude", "commandcode", "vibe")
    return c


class Host(App[None]):
    result = "unset"

    def on_mount(self) -> None:
        self.push_screen(RolesScreen(cfg()), callback=lambda r: setattr(self, "result", r))


def preview(app) -> str:
    return str(app.screen.query_one("#pool-preview").render())


async def test_preview_follows_checkboxes_and_planner():
    app = Host()
    async with app.run_test(size=(120, 60)) as pilot:
        await pilot.pause()
        assert preview(app) == "easy: claude | medium: commandcode | hard: claude | no tasks: vibe"
        app.screen.query_one("#worker-claude", Checkbox).value = False
        await pilot.pause()
        assert preview(app) == "easy: commandcode | medium: vibe | hard: claude"
        app.screen.query_one("#role-planner", Select).value = "codex"
        await pilot.pause()
        assert preview(app).endswith("hard: codex")
        for box in app.screen.query(Checkbox):
            box.value = False
        await pilot.pause()
        assert preview(app) == "easy: commandcode | medium: commandcode | hard: codex"


async def test_save_is_reachable_in_a_small_terminal():
    app = Host()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        save = app.screen.query_one("#roles-ok", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#roles-ok")
        await pilot.pause()
        assert app.result not in ("unset", None)
