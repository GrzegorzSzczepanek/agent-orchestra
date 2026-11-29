"""Textual TUI: agent list, event stream, prompt, diff view and permission dialog."""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.schema import PermissionOption, ToolCallUpdate
from rich.syntax import Syntax
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, DirectoryTree, Footer, Header, Input, Label, RichLog, Select, Static, TextArea

from .config import ROLE_NAMES, Config, describe_pool, save_overrides
from .controller import AgentSpec, Controller, orchestra_mcp_server
from .progress import RunView, TaskView, build_runs
from .render import render_events, status_of
from .staleness import RUNNING
from .store import EventStore
from .worktree import view_diff

HIDDEN_PREFIXES = ("worker:", "role:", "task:")  # task rows are drawn from the run, not from agent names in the log
RUN_KINDS = ("run_start", "task_start", "attempt_start", "task_attempt", "task_end", "run_end",
             "plan_submit", "plan_load", "plan_ok", "plan_goal", "plan_start")
TASK_KINDS = ("task_start", "attempt_start", "task_attempt", "task_end", "hint_applied")
ROW_LABEL = {"scheduler": "▶ task run", "inbox": "✉ messages"}
TASK_STATUS = {"pending": "○ pending", "running": "● working", "done": "✓ done", "failed": "✗ failed",
               "blocked": "⊘ blocked", "skipped": "– skipped", "over_budget": "$ budget"}
IDLE_WARN_S = 45  # a running worker silent this long gets a warning in the table (the watchdog kills it later)
RECENT_S = 600  # without history (F10) an agent that is not live stays listed only this long after its last event
MAX_RELAY = 10  # this many agent->agent messages in a row are relayed before waiting for a human
# Key bindings show in the footer, so labels are short and also fit a narrow (tmux) pane.
BUTTONS = (("b-new", "＋ Agent"), ("b-plan", "▶ Plan"), ("b-msg", "✉ Msg"), ("b-hint", "✎ Hint"),
           ("b-detail", "🔎 Info"), ("b-cancel", "⛔ Cancel"), ("b-diff", "± Diff"), ("b-roles", "⚙ Roles"))
STATUS_ICON = {"done": "✓ done", "idle": "○ idle", "working": "● working", "waiting": "? waiting", "error": "✗ error",
               "stopped": "· stopped", "": "·"}


def _short_path(path: str, limit: int = 30) -> str:
    """Shorten a worktree/repo path to its last meaningful part (e.g. .../worktrees/fix-42 -> fix-42)."""
    p = path.rstrip("/")
    if "/worktrees/" in p:
        return "wt:" + p.rsplit("/worktrees/", 1)[1]
    return "…/" + p.rsplit("/", 1)[-1] if len(p) > limit else p


def _fmt_secs(s: float) -> str:
    s = max(0, int(s))
    return f"{s // 60}:{s % 60:02d}"


def _short_text(text: str, limit: int = 50) -> str:
    """First line of a prompt, cut to limit chars."""
    first = text.strip().splitlines()[0] if text.strip() else ""
    return first if len(first) <= limit else first[: limit - 1] + "…"


class PromptArea(TextArea):
    """Multi-line prompt: Enter submits, Ctrl+J or Shift+Enter adds a line, Tab moves focus."""

    DEFAULT_CSS = """
    PromptArea {
        height: auto;
        min-height: 3;
        max-height: 10;
    }
    """

    @dataclass
    class Submitted(Message):
        """Posted when the user presses Enter in the prompt."""

        value: str
        prompt: "PromptArea"

        @property
        def control(self) -> "PromptArea":
            return self.prompt

    def __init__(self, text: str = "", *, placeholder: str = "", id: str | None = None,
                 classes: str | None = None) -> None:
        super().__init__(text, soft_wrap=True, tab_behavior="focus", show_line_numbers=False,
                         highlight_cursor_line=False, placeholder=placeholder, id=id, classes=classes)

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, value: str) -> None:
        self.load_text(value)
        self.move_cursor((0, 0))

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self.value, self))
            return
        if event.key in ("ctrl+j", "shift+enter"):
            event.stop()
            event.prevent_default()
            self._replace_via_keyboard("\n", *self.selection)
            return
        await super()._on_key(event)


class PermissionScreen(ModalScreen[str | None]):
    """Approval dialog for permissions requested by an agent (ACP request_permission)."""

    BINDINGS = [Binding("escape", "deny", "Deny")]
    DEFAULT_CSS = """
    PermissionScreen { align: center middle; }
    #perm-box { width: 64; height: auto; border: thick $warning; background: $surface; padding: 1 2; }
    #perm-box Button { margin-top: 1; width: 100%; }
    """

    def __init__(self, agent: str, title: str, options: list[PermissionOption]):
        super().__init__()
        self.agent, self.title_text, self.options = agent, title, options

    def compose(self) -> ComposeResult:
        with Vertical(id="perm-box"):
            yield Label(f"Agent [b]{self.agent}[/b] asks for permission:")
            yield Label(self.title_text, id="perm-title", markup=False)
            for i, opt in enumerate(self.options):
                variant = "success" if opt.kind.startswith("allow") else "error"
                yield Button(opt.name, id=f"opt{i}", variant=variant)
            yield Button("Cancel", id="cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        self.dismiss(self.options[int(bid[3:])].option_id if bid.startswith("opt") else None)

    def action_deny(self) -> None:
        self.dismiss(None)


class NewAgentScreen(ModalScreen[tuple[str, str] | None]):
    """Pick an agent type (from agents.toml) and an optional name for a new session."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    NewAgentScreen { align: center middle; }
    #new-box { width: 64; height: auto; border: thick $success; background: $surface; padding: 1 2; }
    #new-box Button { margin-top: 1; width: 100%; }
    """

    def __init__(self, kinds: list[str]):
        super().__init__()
        self.kinds = kinds

    def compose(self) -> ComposeResult:
        with Vertical(id="new-box"):
            yield Label("New agent: name (optional), then pick a type")
            yield Input(placeholder="name, e.g. api-worker", id="new-name")
            for i, kind in enumerate(self.kinds):
                yield Button(kind, id=f"kind{i}", variant="success")
            yield Button("Cancel", id="cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("kind"):
            self.dismiss((self.kinds[int(bid[4:])], self.query_one("#new-name", Input).value.strip()))
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TaskActionScreen(ModalScreen[tuple[str, str] | None]):
    """Pick a task of the run and (optionally) a text: a hint for the worker or a detail view."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    TaskActionScreen { align: center middle; }
    #act-box { width: 70; height: auto; border: thick $primary; background: $surface; padding: 1 2; }
    #act-box Button { margin-top: 1; width: 100%; }
    """

    def __init__(self, title: str, tasks: list[str], preselect: str = "", with_text: bool = True, button: str = "OK"):
        super().__init__()
        self.title_text, self.tasks, self.preselect, self.with_text, self.button = title, tasks, preselect, with_text, button

    def compose(self) -> ComposeResult:
        with Vertical(id="act-box"):
            yield Label(self.title_text)
            yield Select([(t, t) for t in self.tasks], value=self.preselect if self.preselect in self.tasks else self.tasks[0],
                         allow_blank=False, id="act-task")
            if self.with_text:
                yield PromptArea(placeholder="text, e.g. use the foo function from utils.py", id="act-text")
            yield Button(self.button, id="act-ok", variant="success")
            yield Button("Cancel", id="act-cancel")

    def _submit(self) -> None:
        text = self.query_one("#act-text", PromptArea).value.strip() if self.with_text else ""
        if self.with_text and not text:
            self.notify("Enter some text", severity="warning")
            return
        self.dismiss((str(self.query_one("#act-task", Select).value), text))

    @on(Button.Pressed, "#act-ok")
    def ok(self) -> None:
        self._submit()

    @on(PromptArea.Submitted)
    def submitted(self) -> None:
        self._submit()

    @on(Button.Pressed, "#act-cancel")
    def cancel_button(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class MessageScreen(ModalScreen[tuple[str, str] | None]):
    """A message from the user to a running agent (delivered as its next prompt)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    MessageScreen { align: center middle; }
    #msg-box { width: 70; height: auto; border: thick $success; background: $surface; padding: 1 2; }
    #msg-box Button { margin-top: 1; width: 100%; }
    """

    def __init__(self, targets: list[str], preselect: str = ""):
        super().__init__()
        self.targets, self.preselect = targets, preselect

    def compose(self) -> ComposeResult:
        with Vertical(id="msg-box"):
            yield Label("Message to an agent (it gets it as a prompt and may reply with post_message)")
            yield Select([(t, t) for t in self.targets], value=self.preselect if self.preselect in self.targets else self.targets[0],
                         allow_blank=False, id="msg-to")
            yield PromptArea(placeholder="message text", id="msg-text")
            yield Button("Send", id="msg-ok", variant="success")
            yield Button("Cancel", id="msg-cancel")

    def _submit(self) -> None:
        text = self.query_one("#msg-text", PromptArea).value.strip()
        if not text:
            self.notify("Enter some text", severity="warning")
            return
        self.dismiss((str(self.query_one("#msg-to", Select).value), text))

    @on(Button.Pressed, "#msg-ok")
    def ok(self) -> None:
        self._submit()

    @on(PromptArea.Submitted)
    def submitted(self) -> None:
        self._submit()

    @on(Button.Pressed, "#msg-cancel")
    def cancel_button(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "no", "No")]
    DEFAULT_CSS = """
    ConfirmScreen { align: center middle; }
    #conf-box { width: 64; height: auto; border: thick $error; background: $surface; padding: 1 2; }
    #conf-box Button { margin-top: 1; width: 100%; }
    """

    def __init__(self, question: str):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="conf-box"):
            yield Label(self.question)
            yield Button("Yes", id="yes", variant="error")
            yield Button("No", id="no")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        self.dismiss(False)


class RolesScreen(ModalScreen[tuple[dict[str, str], dict[str, str], list[str]] | None]):
    """Choose which agent plays the planner, reviewer and implementer roles, an agent's model, and the worker pool."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    RolesScreen { align: center middle; }
    #roles-box { width: 74; height: auto; max-height: 95%; border: thick $primary; background: $surface; padding: 1 2; }
    #roles-box Button { margin-top: 1; width: 100%; }
    #roles-box Checkbox { margin: 0; }
    .worker-row { height: auto; }
    #pool-preview { height: auto; color: $text-muted; }
    """
    LABEL = {"planner": "planner (writes the plan)", "reviewer": "reviewer (judges the diff)", "implementer": "implementer (worker)"}

    def __init__(self, config: Config):
        super().__init__()
        self.cfg = config

    def _options(self) -> list[tuple[str, str]]:
        return [(f"{n}{'' if a.is_available() else '  (not in PATH)'}", n) for n, a in self.cfg.agents.items()]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="roles-box"):
            yield Label("Who plays each role (an agent missing from PATH is replaced)")
            for role in ROLE_NAMES:
                yield Label(self.LABEL[role])
                yield Select(self._options(), value=self.cfg.role_name(role), allow_blank=False, id=f"role-{role}")
            yield Label("Parallel workers (checked agents run tasks)")
            pool = set(self.cfg.worker_pool) or {self.cfg.role_name("implementer")}
            for n, a in self.cfg.agents.items():
                if a.headless:
                    yield Checkbox(f"{n} [{a.tier}]", value=n in pool, id=f"worker-{n}", classes="worker-row")
            yield Static("", id="pool-preview", markup=False)
            yield Label("Model of the selected agent (empty: default)")
            first = self.cfg.role_name("implementer")
            yield Select(self._options(), value=first if first in self.cfg.agents else next(iter(self.cfg.agents)),
                         allow_blank=False, id="model-agent")
            yield Input(value=self.cfg.agents[first].resolve_model() if first in self.cfg.agents else "",
                        placeholder="model, e.g. deepseek/deepseek-v4.1-flash", id="model-value")
            yield Button("Save", id="roles-ok", variant="success")
            yield Button("Cancel", id="roles-cancel")

    def on_mount(self) -> None:
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        checked = [str(c.id).removeprefix("worker-") for c in self.query(Checkbox) if c.value]
        pool = [n for n in checked if self.cfg.available(n)]
        planner = str(self.query_one("#role-planner", Select).value)
        implementer = str(self.query_one("#role-implementer", Select).value)
        self.query_one("#pool-preview", Static).update(describe_pool(pool, planner, implementer))

    @on(Checkbox.Changed)
    def _worker_toggled(self, event: Checkbox.Changed) -> None:
        self._refresh_preview()

    @on(Select.Changed, "#role-planner")
    @on(Select.Changed, "#role-implementer")
    def _role_changed(self, event: Select.Changed) -> None:
        self._refresh_preview()

    @on(Select.Changed, "#model-agent")
    def model_agent_changed(self, event: Select.Changed) -> None:
        if event.value in self.cfg.agents:
            self.query_one("#model-value", Input).value = self.cfg.agents[str(event.value)].resolve_model()

    @on(Button.Pressed, "#roles-ok")
    def ok(self) -> None:
        roles = {r: str(self.query_one(f"#role-{r}", Select).value) for r in ROLE_NAMES}
        workers = [str(c.id).removeprefix("worker-") for c in self.query("Checkbox") if c.value]
        agent = str(self.query_one("#model-agent", Select).value)
        model = self.query_one("#model-value", Input).value.strip()
        current = self.cfg.agents[agent].resolve_model()
        self.dismiss((roles, {agent: model} if model != current else {}, workers))

    @on(Button.Pressed, "#roles-cancel")
    def cancel_button(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PlanFilePicker(ModalScreen[str | None]):
    """File browser for the plan JSON: DirectoryTree filtered to *.json, returns the chosen path."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    PlanFilePicker { align: center middle; }
    #picker-box { width: 80; height: 24; border: thick $primary; background: $surface; padding: 1 2; }
    #picker-tree { height: 1fr; }
    """

    def __init__(self, start: Path):
        super().__init__()
        self.start = start

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-box"):
            yield Label("Select a plan .json file (Enter to choose, Esc to cancel)")
            yield DirectoryTree(self.start, id="picker-tree")

    def on_mount(self) -> None:
        tree = self.query_one("#picker-tree", DirectoryTree)
        tree.show_files = True
        tree.show_dirs = True
        try:
            tree.path = self.start
        except Exception:
            pass

    @on(DirectoryTree.FileSelected, "#picker-tree")
    def file_selected(self, event: DirectoryTree.FileSelected) -> None:
        if event.path.suffix == ".json":
            self.dismiss(str(event.path))
        else:
            self.notify("Choose a .json file", severity="warning")

    def action_cancel(self) -> None:
        self.dismiss(None)


class PlanScreen(ModalScreen[tuple[str, str] | None]):
    """Your own work split: a goal for the planner or a ready JSON plan file (no Claude Code style client)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    PlanScreen { align: center middle; }
    #plan-box { width: 76; height: auto; border: thick $success; background: $surface; padding: 1 2; }
    #plan-box Button { margin-top: 1; width: 100%; }
    #plan-file-row { height: auto; }
    #plan-file { width: 1fr; }
    #plan-box #plan-browse { width: auto; min-width: 14; }
    """

    def __init__(self, planner: str, default_file: str, repo: Path | None = None):
        super().__init__()
        self.planner, self.default_file = planner, default_file
        self.repo = repo or Path(".")

    def compose(self) -> ComposeResult:
        with Vertical(id="plan-box"):
            yield Label(f"Goal: the planner ({self.planner}) splits it into tasks")
            yield PromptArea(placeholder="e.g. add e-mail validation with tests", id="plan-goal")
            yield Button("Plan and run", id="plan-goal-ok", variant="success")
            yield Label("Or your own split: a JSON plan file (template: init-plan)")
            with Horizontal(id="plan-file-row"):
                yield Input(value=self.default_file, placeholder="path to plan.json", id="plan-file")
                yield Button("📁 Browse", id="plan-browse")
            yield Button("Run plan from file", id="plan-file-ok", variant="primary")
            yield Button("Cancel", id="plan-cancel")

    @on(Button.Pressed, "#plan-browse")
    def browse(self) -> None:
        self.app.push_screen(PlanFilePicker(self.repo), callback=self._file_picked)

    def _file_picked(self, path: str | None) -> None:
        if path:
            self.query_one("#plan-file", Input).value = path

    @on(Button.Pressed, "#plan-goal-ok")
    def goal_ok(self) -> None:
        goal = self.query_one("#plan-goal", PromptArea).value.strip()
        if goal:
            self.dismiss(("goal", goal))
        else:
            self.notify("Enter a goal", severity="warning")

    @on(Button.Pressed, "#plan-file-ok")
    def file_ok(self) -> None:
        path = self.query_one("#plan-file", Input).value.strip()
        if path:
            self.dismiss(("file", path))
        else:
            self.notify("Enter a file path", severity="warning")

    @on(PromptArea.Submitted, "#plan-goal")
    def goal_submitted(self) -> None:
        self.goal_ok()

    @on(Input.Submitted, "#plan-file")
    def file_submitted(self) -> None:
        self.file_ok()

    @on(Button.Pressed, "#plan-cancel")
    def cancel_button(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class OrchestraApp(App[None]):
    TITLE = "agent-orchestra"
    CSS = """
    #toolbar { height: 3; }
    #toolbar Button { margin-right: 0; min-width: 0; padding: 0 1; }
    #rolebar { height: 1; color: $text-muted; padding: 0 1; }
    #stalebar { height: 1; color: $warning; display: none; padding: 0 1; }
    #side { width: 62%; min-width: 44; max-width: 104; border-right: solid $primary; }
    #main { width: 1fr; }
    #inspector { display: none; width: 34%; min-width: 30; border-left: solid $secondary; padding: 0 1; }
    .inspecting #side { width: 40%; min-width: 30; }
    #inspector RichLog { height: 1fr; }
    #log, #diff { height: 1fr; }
    #diff { display: none; border-top: solid $secondary; }
    #hint { height: auto; color: $text-muted; padding: 0 1; }
    #prompt { dock: bottom; }
    """
    BINDINGS = [
        Binding("f1", "toggle_inspector", "Prompt"),
        Binding("f2", "toggle_diff", "Diff"),
        Binding("f3", "message", "Message"),
        Binding("f4", "hint", "Hint"),
        Binding("f5", "detail", "Details"),
        Binding("f6", "cancel_run", "Cancel run"),
        Binding("f7", "plan", "Plan"),
        Binding("f8", "roles", "Roles"),
        Binding("f9", "toggle_full_log", "Full log"),
        Binding("f10", "toggle_history", "History"),
        Binding("ctrl+n", "new_agent", "New agent"),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    def __init__(self, store: EventStore, controller: Controller | None = None, poll_s: float = 0.2,
                 config: Config | None = None, repo: Path | None = None, config_path: Path | None = None):
        super().__init__()
        self.store, self.controller, self.poll_s = store, controller, poll_s
        self.config, self.repo, self.config_path = config, repo, config_path
        self.selected = ""
        self.compact = True  # F9 switches to the full log (reasoning, raw tool output, full paths)
        self.history = False  # F10 also shows old runs and agents that are no longer around
        self._seen: dict[str, float] = {}  # agent -> time of its last event
        self._shown: set[str] = set()  # agent rows currently in the table
        self._last_id = 0
        self._status: dict[str, str] = {}
        self._where: dict[str, str] = {}   # agent -> cwd/worktree from session_start
        self._goal: dict[str, str] = {}    # agent -> current prompt (short) from prompt_start
        self._full_prompt: dict[str, str] = {}  # agent -> full text of its last prompt (for the inspector)
        self._run_events: list = []
        self._task_run = ""
        self._msg_last = 0
        self._relay_chain = 0
        if controller is not None:
            controller.permission_handler = self.ask_permission

    # --- layout ---
    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="toolbar"):
            for bid, label in BUTTONS:
                yield Button(label, id=bid)
        yield Static("", id="rolebar", markup=False)
        yield Static("", id="stalebar", markup=False)
        with Horizontal():
            with Vertical(id="side"):
                yield DataTable(id="agents", cursor_type="row")
            with Vertical(id="main"):
                yield RichLog(id="log", wrap=True, min_width=20, highlight=False, markup=False)
                yield RichLog(id="diff", wrap=False, highlight=False, markup=False)
                yield Static("", id="hint")
                yield PromptArea(placeholder="Select an agent or a task on the left (Ctrl+J new line)", id="prompt")
            with Vertical(id="inspector"):
                yield RichLog(id="inspect", wrap=True, min_width=20, highlight=False, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        # widget references: self.query_one searches the active screen, which fails while a modal is on top
        self._table = self.query_one("#agents", DataTable)
        self._log = self.query_one("#log", RichLog)
        self._diff = self.query_one("#diff", RichLog)
        self._hint = self.query_one("#hint", Static)
        self._inspector = self.query_one("#inspector", Vertical)
        self._inspect = self.query_one("#inspect", RichLog)
        self._inspect.can_focus = False
        self._prompt = self.query_one("#prompt", PromptArea)
        self._rolebar = self.query_one("#rolebar", Static)
        self._stalebar = self.query_one("#stalebar", Static)
        self._jobs: set[asyncio.Task] = set()
        self._task_last: dict[str, float] = {}  # task row -> time of the worker's last step (stall detection)
        self._tasks_view: dict[str, TaskView] = {}
        # Tab goes from the table straight to the prompt (scroll logs with the mouse, use buttons or F keys)
        self._log.can_focus = False
        self._diff.can_focus = False
        for b in self.query("#toolbar Button"):
            b.can_focus = False
        table = self._table
        for key, label in (("agent", "agent / task"), ("status", "status"), ("model", "model"), ("time", "time"),
                           ("tin", "in"), ("cache", "cached"), ("tout", "out"),
                           ("cost", "$"), ("where", "where"), ("goal", "goal / prompt")):
            table.add_column(label, key=key)
        msgs = self.store.messages(0, limit=1_000_000)
        self._msg_last = msgs[-1].id if msgs else 0  # old messages are not replayed to agents
        self.set_interval(self.poll_s, self.poll)
        self.set_interval(1.0, self._tick_tasks)  # elapsed time and idle warning tick every second
        self.set_interval(2.0, self.refresh_roles)  # `orchestra roles` or another process may have changed the roles
        self.set_interval(10.0, self.check_code)  # the code on disk may have changed since this process started
        self.refresh_roles()
        self.check_code()
        if self.controller is not None:
            self.run_worker(self.controller.start_all(), exclusive=False)
        self.poll()

    def refresh_roles(self) -> None:
        if self.config is None or self.repo is None:
            self._rolebar.update("")
            return
        self.config.reload_overrides(self.repo)
        parts = []
        for role in ROLE_NAMES:
            info = self.config.role_info(role)
            model = self.config.agents[info.effective].resolve_model() if info.effective in self.config.agents else ""
            parts.append(f"{role}: {info.effective or '?'}{f' [{model}]' if model and role == 'implementer' else ''}{' *' if info.changed else ''}")
        workers = self.config.workers()
        if len(workers) > 1:
            parts.append("workers: " + ",".join(workers) + " (parallel)")
        self._rolebar.update("Roles: " + " | ".join(parts) + "   (* = changed, F8)")

    def check_code(self) -> None:
        """Show the stale-code warning bar when the running code no longer matches the code on disk."""
        message = RUNNING.stale_message()
        if message:
            self._stalebar.update(message)
            self._stalebar.display = True
        else:
            self._stalebar.display = False

    async def on_unmount(self) -> None:
        for job in self._jobs:
            job.cancel()
        if self.controller is not None:
            await self.controller.aclose()

    # --- which row sees which events ---
    def _belongs(self, ev, sel: str) -> bool:
        if sel == "scheduler" and not self.history:
            return ev.agent == sel and self._in_current_run(ev)
        if sel.startswith("task:"):
            tid = sel[5:]
            if ev.agent == sel and not self.history and ev.payload.get("run_id") not in (None, self._task_run):
                return False
            return ev.agent == sel or (ev.kind in TASK_KINDS and ev.payload.get("task_id") == tid
                                       and ev.payload.get("run_id") == self._task_run)
        return ev.agent == sel

    def _in_current_run(self, ev) -> bool:
        run = self._latest_run()
        if run is None:
            return True
        if rid := ev.payload.get("run_id"):
            return rid == run.run_id
        return ev.ts >= run.started - 60  # plan_* events come just before the run and carry no run_id

    def _visible(self, agent: str) -> bool:
        if self.history or agent in ROW_LABEL:
            return True
        if self.controller is not None and agent in self.controller.specs:
            return True
        return self._status.get(agent) != "stopped" and time.time() - self._seen.get(agent, 0) < RECENT_S

    def _sync_rows(self) -> None:
        """Add and remove agent rows (not task rows) according to the current/history view."""
        for agent in [a for a in self._status if not a.startswith("task:")]:
            show = self._visible(agent)
            if show and agent not in self._shown:
                self._table.add_row(ROW_LABEL.get(agent, agent), "", "", "", "0", "", "0", "0.00", "", "", key=agent)
                self._shown.add(agent)
            elif not show and agent in self._shown:
                self._table.remove_row(agent)
                self._shown.discard(agent)

    def action_toggle_history(self) -> None:
        self.history = not self.history
        self._sync_rows()
        self._update_totals()
        if self.selected:
            self.select_agent(self.selected if self.selected in self._shown or self.selected.startswith("task:")
                              else "scheduler" if "scheduler" in self._shown else "")
        self.notify("History: all runs and agents" if self.history else "Current run only (F10 shows history)")

    # --- event log polling ---
    def poll(self) -> None:
        events = self.store.events(since_id=self._last_id, limit=2000)
        table = self._table
        run_changed = False
        if events:
            self._last_id = events[-1].id
            for ev in events:
                if ev.kind in RUN_KINDS:
                    self._run_events.append(ev)
                    run_changed = True
                if ev.agent.startswith(HIDDEN_PREFIXES):
                    continue
                self._status.setdefault(ev.agent, "")
                self._seen[ev.agent] = ev.ts
                if ev.kind == "worker_step" and ev.agent.startswith("task:"):
                    self._task_last[ev.agent] = ev.ts
                self._status[ev.agent] = status_of(ev.kind, self._status[ev.agent])
                # track where the agent works and what it is doing right now
                if ev.kind == "session_start" and ev.payload.get("cwd"):
                    self._where[ev.agent] = _short_path(ev.payload["cwd"])
                if ev.kind == "prompt_start" and ev.payload.get("text"):
                    self._goal[ev.agent] = _short_text(ev.payload["text"], 50)
                    self._full_prompt[ev.agent] = ev.payload["text"][:20000]
            previous_run = self._task_run
            self._sync_rows()
            if run_changed:
                self._refresh_tasks()
            if not self.selected and self._shown:
                self.select_agent("scheduler" if "scheduler" in self._shown and self._task_run else
                                  next(a for a in self._status if a in self._shown))
            elif self.selected == "scheduler" and previous_run != self._task_run and not self.history:
                self.select_agent("scheduler")  # a new run replaces the log of the previous one
            elif self.selected:
                for line in render_events([e for e in events if self._belongs(e, self.selected)], self.compact):
                    self._log.write(line)
            if self._inspector.display and (run_changed or any(e.agent == self.selected for e in events)):
                self._fill_inspector()
        self._sync_rows()  # old rows disappear over time too
        self._update_totals()
        self._relay()

    def _update_totals(self) -> None:
        table = self._table
        for agent, tot in self.store.totals().items():
            if agent in self._shown:
                table.update_cell(agent, "status", STATUS_ICON.get(self._status[agent], self._status[agent]), update_width=True)
                table.update_cell(agent, "tin", f"{int(tot['tokens_in'])}", update_width=True)
                table.update_cell(agent, "tout", f"{int(tot['tokens_out'])}", update_width=True)
                table.update_cell(agent, "cost", f"{tot['cost']:.2f}", update_width=True)
                if agent in self._where:
                    table.update_cell(agent, "where", self._where[agent], update_width=True)
                if agent in self._goal:
                    table.update_cell(agent, "goal", self._goal[agent], update_width=True)

    def _latest_run(self) -> RunView | None:
        runs = list(build_runs(self._run_events).values())
        # the newest run: an older one that never logged its end (killed process) must not stay "current" forever
        return max(runs, key=lambda r: r.started, default=None)

    def _refresh_tasks(self) -> None:
        """Task rows of the latest run: state and tokens, visible right after run_plan."""
        run, table = self._latest_run(), self._table
        if run is None:
            return
        if run.run_id != self._task_run:  # new run: old task rows disappear
            for key in [k for k in self._status if k.startswith("task:")]:
                table.remove_row(key)
                del self._status[key]
            self._task_run = run.run_id
            if "scheduler" in self._status:  # a new run: show its log right away instead of an idle agent
                table.move_cursor(row=table.get_row_index("scheduler"))
        for t in run.tasks.values():
            key, status = f"task:{t.id}", TASK_STATUS.get(t.status, t.status)
            if key not in self._status:
                self._status[key] = t.status
                table.add_row(f"   ▸ {t.id}", status, "", "", str(max(t.tokens_in - t.cache_read, 0)), str(t.cache_read),
                              str(t.tokens_out), "-", "", "", key=key)
            else:
                table.update_cell(key, "status", status + (f" ({t.attempts})" if t.attempts else ""), update_width=True)
                table.update_cell(key, "tin", str(max(t.tokens_in - t.cache_read, 0)), update_width=True)
                table.update_cell(key, "cache", str(t.cache_read), update_width=True)
                table.update_cell(key, "tout", str(t.tokens_out), update_width=True)
            self._tasks_view[key] = t
        done = sum(t.status == "done" for t in run.tasks.values())
        failed = [t for t in run.tasks.values() if t.status == "failed"]
        title = f"run {run.run_id}: {done}/{len(run.tasks)} done" + (" (finished)" if run.finished else "")
        if run.finished and failed:
            title += f" — first error: {failed[0].id}: {(failed[0].error or '')[:60]}"
        self.sub_title = title
        self._tick_tasks()

    def _tick_tasks(self) -> None:
        """Model, elapsed time and idle warning of every task row (updates once a second, also while nothing happens)."""
        if not hasattr(self, "_tasks_view"):
            return
        now, stalled, running = time.time(), 0, 0
        for key, t in self._tasks_view.items():
            if key not in self._status:
                continue
            model = (f"{t.worker}/{t.model.split('/')[-1]}" if t.model else t.worker)
            self._table.update_cell(key, "model", ("⬆ " if t.escalated else "") + model, update_width=True)
            if t.status == "running":
                running += 1
                start = t.attempt_started or t.started
                last = max(self._task_last.get(key, 0.0), start)
                idle = now - last
                label = f"{_fmt_secs(now - start)}"
                if t.streams and idle >= IDLE_WARN_S:
                    stalled += 1
                    label += f" ⚠ idle {_fmt_secs(idle)}"
                self._table.update_cell(key, "time", label, update_width=True)
            elif t.ended and t.started:
                self._table.update_cell(key, "time", _fmt_secs(t.ended - t.started), update_width=True)
        base = self.sub_title.split("  ·  ")[0]
        self.sub_title = base + (f"  ·  {running} running" if running else "") + (f", {stalled} idle ⚠" if stalled else "")

    def select_agent(self, name: str) -> None:
        self.selected = name
        log = self._log
        log.clear()
        if name.startswith("task:"):
            evs = [e for e in self.store.events(limit=100000) if self._belongs(e, name)]
        else:
            evs = self.store.events(agent=name, limit=100000 if name == "scheduler" else 5000)
            if name == "scheduler":
                evs = [e for e in evs if self._belongs(e, name)]
        days: dict[str, list] = {}
        for ev in evs:
            days.setdefault(time.strftime("%d.%m.%Y", time.localtime(ev.ts)), []).append(ev)
        for day, group in days.items():
            if day != time.strftime("%d.%m.%Y"):  # older entries show their date, lines only carry the time
                log.write(f"── {day} ──")
            for line in render_events(group, self.compact):
                log.write(line)
        self._update_hint()
        if self._inspector.display:
            self._fill_inspector()

    def action_toggle_inspector(self) -> None:
        self._inspector.display = not self._inspector.display
        self.set_class(self._inspector.display, "inspecting")
        if self._inspector.display:
            self._fill_inspector()

    @on(DataTable.RowSelected)
    def row_clicked(self, event: DataTable.RowSelected) -> None:
        """A click (or Enter) on a row opens the side panel with the prompt that agent got."""
        if not self._inspector.display:
            self.action_toggle_inspector()
        else:
            self._fill_inspector()

    def _fill_inspector(self) -> None:
        """Side panel: who the selected agent/task is and the exact prompt it received."""
        box, name = self._inspect, self.selected
        box.clear()
        if not name:
            return
        rule = "─" * 30
        t = self._tasks_view.get(name) if name.startswith("task:") else None
        if t is not None:
            who = f"{t.worker}/{t.model.split('/')[-1]}" if t.model else (t.worker or "-")
            box.write(Text(f"{name[5:]}", style="bold cyan"))
            box.write(Text(f"model: {who}" + ("  ⬆ escalated" if t.escalated else ""), style="bold"))
            box.write(f"status: {t.status}, attempts: {t.attempts}, difficulty: {t.difficulty or '-'}")
            if t.depends_on:
                box.write("depends on: " + ", ".join(t.depends_on))
            box.write(Text(rule, style="dim"))
            box.write(Text("PROMPT FROM THE PLANNER" + ("" if t.prompt else " (task description, no attempt yet)"),
                           style="bold yellow"))
            box.write(t.prompt or t.description or "(empty)")
            return
        cfg = self.config.agents.get(name) if self.config is not None else None
        box.write(Text(ROW_LABEL.get(name, name), style="bold cyan"))
        if cfg is not None:
            box.write(Text(f"model: {cfg.resolve_model() or '-'}", style="bold"))
        box.write(f"status: {self._status.get(name) or '-'}")
        if self._where.get(name):
            box.write(f"where: {self._where[name]}")
        box.write(Text(rule, style="dim"))
        box.write(Text("LAST PROMPT", style="bold yellow"))
        box.write(self._full_prompt.get(name) or "(no prompt yet)")

    def action_toggle_full_log(self) -> None:
        self.compact = not self.compact
        if self.selected:
            self.select_agent(self.selected)
        self.notify("Compact log" if self.compact else "Full log (F9 returns to compact)")

    def _update_hint(self) -> None:
        name = self.selected
        if name.startswith("task:"):
            tid = name[5:]
            self._hint.update(f"Task {tid}. Text below is a hint for the next attempt. "
                              "F5 error and tests, F6 cancel, F9 full log.")
            self._prompt.placeholder = f"Hint for task {tid} + Enter"
        elif self.controller is not None and name in self.controller.specs:
            self._hint.update(f"Agent {name}: text below is a prompt. F3 sends your message to any agent, "
                              "agents message each other (post_message), see the messages row.")
            self._prompt.placeholder = f"Prompt for {name} + Enter"
        elif name == "scheduler":
            self._hint.update("Task run (run_plan): start, attempts, results. Select a task below to watch its worker.")
            self._prompt.placeholder = "Select an agent (prompt) or a task (hint)"
        elif name == "inbox":
            self._hint.update("All messages: user, agents and reviewer.")
            self._prompt.placeholder = "Select an agent (prompt) or a task (hint)"
        else:
            self._hint.update("")
            self._prompt.placeholder = "Select an agent (prompt) or a task (hint)"

    @on(DataTable.RowHighlighted)
    def row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        name = event.row_key.value if event.row_key is not None else None
        if name and name != self.selected:
            self.select_agent(name)

    # --- prompt ---
    @on(PromptArea.Submitted, "#prompt")
    def submit_prompt(self, event: PromptArea.Submitted) -> None:
        text = event.value.strip()
        event.prompt.value = ""
        if text.startswith("/"):
            self.run_command(text)
            return
        if not text:
            return
        if not self.selected:  # prompt before the first poll: keep the text, pick the first agent
            agents = [a for a in self.store.agents() if not a.startswith(HIDDEN_PREFIXES)]
            if not agents:
                return
            self.select_agent(agents[0])
        if self.selected.startswith("task:"):
            self.send_hint(self.selected[5:], text)
        elif self.controller is not None and self.selected in self.controller.specs:
            self.run_worker(self.controller.send(self.selected, text), exclusive=False)
        else:
            self.notify("Select an agent (prompt) or a task (hint) on the left", severity="warning")

    # --- button and F key actions ---
    @on(Button.Pressed, "#toolbar Button")
    def toolbar_pressed(self, event: Button.Pressed) -> None:
        {"b-new": self.action_new_agent, "b-plan": self.action_plan, "b-roles": self.action_roles,
         "b-msg": self.action_message, "b-hint": self.action_hint,
         "b-detail": self.action_detail, "b-cancel": self.action_cancel_run,
         "b-diff": lambda: self.run_worker(self.action_toggle_diff(), exclusive=False)}[event.button.id or ""]()

    def _tasks_or_warn(self) -> RunView | None:
        run = self._latest_run()
        if run is None or not run.tasks:
            self.notify("No run_plan run yet. Ask Claude to split the task between workers.", severity="warning")
            return None
        return run

    def action_message(self) -> None:
        targets = list(self.controller.sessions) if self.controller else []
        if not targets:
            self.notify("No running agents. Add one with the ＋ Agent button (Ctrl+N)", severity="warning")
            return
        self.push_screen(MessageScreen(targets, self.selected), callback=self._message_chosen)

    def _message_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice:
            self.store.post_message("user", choice[0], choice[1])  # _relay delivers it on the next poll
            self.notify(f"Sent to {choice[0]}")

    def action_hint(self) -> None:
        run = self._tasks_or_warn()
        if run is not None:
            pre = self.selected[5:] if self.selected.startswith("task:") else ""
            self.push_screen(TaskActionScreen("Hint for the worker (added to its next attempt)", list(run.tasks), pre,
                                              True, "Send hint"), callback=self._hint_chosen)

    def _hint_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice:
            self.send_hint(*choice)

    def send_hint(self, tid: str, text: str) -> None:
        run = self._latest_run()
        if run is None or tid not in run.tasks:
            self.notify("No such task in the run", severity="warning")
            return
        if run.finished:
            self.notify("The run has finished, a hint has no effect. Ask Claude to retry the task.",
                        severity="warning")
            return
        self.store.post_message("user", f"task:{run.run_id}:{tid}", text, thread=run.run_id)
        self.notify(f"The hint for {tid} goes to the worker's next attempt")

    def action_detail(self) -> None:
        run = self._tasks_or_warn()
        if run is None:
            return
        if self.selected.startswith("task:"):
            self.show_detail(self.selected[5:])
        else:
            self.push_screen(TaskActionScreen("Task details", list(run.tasks), "", False, "Show"),
                             callback=lambda c: c and self.show_detail(c[0]))

    def action_cancel_run(self) -> None:
        run = self._latest_run()
        if run is None or run.finished:
            self.notify("No run in progress", severity="warning")
            return
        self.push_screen(ConfirmScreen(f"Cancel run {run.run_id}? Running workers will be killed."),
                         callback=lambda yes: yes and self._do_cancel(run.run_id))

    def _do_cancel(self, run_id: str) -> None:
        self.store.post_message("user", f"run:{run_id}", "cancel", thread=run_id)
        self.notify(f"Cancelling run {run_id}...")

    def show_detail(self, tid: str) -> None:
        run = self._latest_run()
        evs = [e for e in self.store.events(kind="task_attempt", limit=100000)
               if run is not None and e.payload.get("run_id") == run.run_id and e.payload.get("task_id") == tid]
        key = f"task:{tid}"
        if key in self._status:
            self.select_agent(key)
            try:
                self._table.move_cursor(row=self._table.get_row_index(key))
            except Exception:  # noqa: BLE001
                pass
        if not evs:
            self._log.write(f"── {tid}: no finished attempts (the worker is still busy or waiting for dependencies)")
            return
        p = evs[-1].payload
        self._log.write(f"── {tid}, attempt {p.get('attempt')}: {p.get('status')} (directory: {p.get('cwd') or '.'})")
        for label, k in (("test_cmd", "test_cmd"), ("files", "files"), ("error", "error"),
                         ("test output", "test_output"), ("worker reply", "worker_text")):
            if p.get(k):
                self._log.write(f"[{label}] {p[k]}")

    # --- text shortcuts (optional, same as the buttons) ---
    def run_command(self, text: str) -> None:
        cmd, _, rest = text.partition(" ")
        if cmd == "/cancel":
            self.action_cancel_run()
        elif cmd == "/hint":
            tid, _, hint = rest.strip().partition(" ")
            if not hint.strip():
                self.notify("Usage: /hint <task> <text> (or the Hint button)", severity="warning")
            else:
                self.send_hint(tid, hint.strip())
        elif cmd == "/detail":
            self.show_detail(rest.strip())
        elif cmd == "/msg":
            to, _, body = rest.strip().partition(" ")
            if to and body.strip():
                self._message_chosen((to, body.strip()))
            else:
                self.notify("Usage: /msg <agent> <text> (or the Msg button)", severity="warning")
        else:
            self.notify("Shortcuts: /hint, /detail, /cancel, /msg. The buttons at the top do the same.", severity="warning")

    # --- agent <-> agent messaging ---
    def _relay(self) -> None:
        """Messages (from you or from agents via post_message) to a running agent are delivered to it as prompts."""
        if self.controller is None:
            return
        for m in self.store.messages(self._msg_last):
            self._msg_last = m.id
            if m.to_agent not in self.controller.sessions or m.to_agent == m.from_agent:
                continue
            if m.from_agent == "user":
                self._relay_chain = 0
            else:
                self._relay_chain += 1
                if self._relay_chain > MAX_RELAY:
                    if self._relay_chain == MAX_RELAY + 1:
                        self.notify(f"Agents exchanged {MAX_RELAY} messages without you, relaying is paused. "
                                    "Message one of them (F3) to resume.", severity="warning")
                    continue
            text = (f"[orchestra] Message from {m.from_agent}: {m.body}\n"
                    f"(If a reply is needed, use the post_message tool to {m.from_agent}. "
                    "Do not reply to a mere acknowledgement.)")
            self.run_worker(self.controller.send(m.to_agent, text), exclusive=False)

    # --- role ---
    def action_roles(self) -> None:
        if self.config is None or self.repo is None:
            self.notify("Roles need agents.toml and a repo (run without --demo)", severity="warning")
            return
        self.push_screen(RolesScreen(self.config), callback=self._roles_chosen)

    def _roles_chosen(self, choice: tuple[dict[str, str], dict[str, str], list[str]] | None) -> None:
        if choice is None or self.config is None or self.repo is None:
            return
        roles, models, workers = choice
        save_overrides(self.repo, roles=roles, models=models, workers=workers)
        self.refresh_roles()
        self.notify("Roles saved. They apply from the next run (also for Claude via MCP).")

    # --- plan: a goal for the planner or your own file ---
    def action_plan(self) -> None:
        if self.config is None or self.repo is None:
            self.notify("Plan needs agents.toml and a repo (run without --demo)", severity="warning")
            return
        default = next((p for p in (".orchestra/plan.json", "plan.json") if (self.repo / p).is_file()), "")
        self.push_screen(PlanScreen(self.config.role_name("planner"), default, repo=self.repo), callback=self._plan_chosen)

    def _plan_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice is None:
            return
        mode, text = choice
        self.store.add_event("scheduler", "plan_submit", {"mode": mode, "text": text[:200]})
        self.notify(f"Plan: {mode} -> {text[:80]}", timeout=8)
        job = asyncio.ensure_future(self._plan_job(*choice))
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    async def _plan_job(self, mode: str, text: str) -> None:
        assert self.config is not None and self.repo is not None
        from .agents_io import headless_ask, repo_files
        from .plan import Plan, PlanError, make_plan
        from .scheduler import RunOptions, Scheduler

        self.config.reload_overrides(self.repo)
        try:
            if mode == "file":
                path = Path(text).expanduser()
                path = path if path.is_absolute() else self.repo / path
                self.store.add_event("scheduler", "plan_load", {"file": str(path)})
                plan = Plan.model_validate_json(path.read_text(encoding="utf-8"))
                self.store.add_event("scheduler", "plan_ok", {"tasks": len(plan.tasks), "goal": plan.goal[:200]})
            else:
                planner = self.config.role_name("planner")
                self.notify(f"Planning with {planner}, this may take up to a minute...")
                self.store.add_event("scheduler", "plan_goal", {"planner": planner, "goal": text[:200]})
                ask = headless_ask(self.config, "planner", self.repo, store=self.store)
                plan = await make_plan(text, ask, repo_files=await repo_files(self.repo))
        except (OSError, ValueError, PlanError, RuntimeError, KeyError) as exc:
            self.store.add_event("scheduler", "error", {"error": f"Planning failed: {exc}"})
            self.notify(f"Planning failed: {exc}", severity="error", timeout=15)
            return
        from .plan import preflight

        problems = preflight(plan, self.repo)
        if problems:
            self.store.add_event("scheduler", "error", {"error": "Preflight failed: " + "; ".join(problems)})
            self.notify("Preflight failed, run not started:\n" + "\n".join(problems[:6]), severity="error", timeout=20)
            return
        self.store.add_event("scheduler", "plan_start", {"tasks": len(plan.tasks), "goal": plan.goal[:200]})
        self.notify(f"Plan ready: {len(plan.tasks)} tasks, starting workers...", timeout=10)
        opts = RunOptions(parallel=2, escalate=False)  # failures stay visible, no silent escalation to the expensive model
        try:
            report = await Scheduler(self.config, self.repo, self.store, opts).run(plan)
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Run aborted: {exc}", severity="error", timeout=15)
            return
        self.notify(f"Run {report.run_id} finished. Branch to review: {report.integration_branch}", timeout=20)

    # --- new agent ---
    def action_new_agent(self) -> None:
        if self.controller is None or self.config is None or self.repo is None:
            self.notify("New sessions need agents.toml and a repo (run without --demo)", severity="warning")
            return
        kinds = [n for n, a in self.config.agents.items() if a.acp]
        self.push_screen(NewAgentScreen(kinds), callback=self._new_agent_chosen)

    def _new_agent_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice is None:
            return
        self.run_worker(self._spawn(*choice), exclusive=False)

    async def _spawn(self, kind: str, name: str) -> None:
        assert self.config is not None and self.repo is not None and self.controller is not None
        from .worktree import create_worktree

        base = name or kind
        existing, n, final = set(self.controller.specs) | set(self.store.agents()), 1, base
        while final in existing:
            n += 1
            final = f"{base}-{n}"
        agent = self.config.agents[kind]
        try:
            wt = await create_worktree(self.repo, name=final)
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Could not create a worktree: {exc}", severity="error")
            return
        self.store.add_event(final, "context", {"note": f"new agent {kind}"})
        mcp = (orchestra_mcp_server(final, self.repo, self.config_path, self.store.path),) if self.config_path else ()
        await self.controller.add_agent(AgentSpec(final, agent.acp, str(wt.path), mcp_servers=mcp, env=agent.acp_env()))
        self.notify(f"Agent {final} started in {wt.path}")

    # --- diff ---
    async def action_toggle_diff(self) -> None:
        diff_log = self._diff
        if diff_log.display:
            diff_log.display = False
            return
        diff_log.display = True
        diff_log.clear()
        cwd = self.controller.cwds.get(self.selected) if self.controller else None
        if not cwd:
            diff_log.write("No worktree for the selected agent.")
            return
        try:
            text = await view_diff(cwd)
        except Exception as exc:  # noqa: BLE001
            diff_log.write(f"Git error: {exc}")
            return
        diff_log.write(Syntax(text, "diff") if text.strip() else "No changes against HEAD.")

    # --- permissions ---
    async def ask_permission(self, agent: str, tool_call: ToolCallUpdate, options: list[PermissionOption]) -> str | None:
        fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        def done(result: Any) -> None:
            if not fut.done():
                fut.set_result(result)

        self.push_screen(PermissionScreen(agent, tool_call.title or tool_call.tool_call_id, options), callback=done)
        return await fut


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="orchestra-tui", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Terminal UI of the agent orchestrator: agents, event stream, prompts, tasks and diffs.",
        epilog="Keys:\n  Ctrl+N new agent   F1 prompt panel   F2 diff   F3 message   F4 hint   F5 task details\n"
               "  F6 cancel run      F7 plan   F8 roles     F9 full log   Ctrl+Q quit\n\n"
               "Examples:\n"
               "  orchestra-tui --repo ~/src/project\n"
               "  orchestra-tui --agents claude,commandcode\n"
               "  orchestra-tui --demo")
    ap.add_argument("--repo", default=".", help="git repository where agent worktrees are created (default: current directory)")
    ap.add_argument("--config", default="agents.toml", help="path to agents.toml (default: ./agents.toml)")
    ap.add_argument("--db", default=None, help="event database path (default: <repo>/.orchestra/events.db)")
    ap.add_argument("--agents", default="", help="comma separated agents from agents.toml to start right away; add more with ＋ Agent")
    ap.add_argument("--demo", action="store_true", help="two mock agents in a temporary directory, no accounts needed")
    args = ap.parse_args(argv)

    from .node_env import ensure_node

    ensure_node()
    repo = Path(args.repo).resolve()
    store = EventStore(args.db or repo / ".orchestra" / "events.db")

    config, config_path = None, None
    if args.demo:
        tmp = Path(tempfile.mkdtemp(prefix="orchestra-demo-"))
        specs = []
        for name in ("alpha", "beta"):
            d = tmp / name
            d.mkdir()
            specs.append(AgentSpec(name, [sys.executable, "-m", "orchestra.testing.mock_agent"], str(d)))
    else:
        from .config import load_config, resolve_config
        from .controller import specs_from_config

        from .worktree import ensure_local_exclude

        ensure_local_exclude(repo)
        config_path = resolve_config(args.config).resolve()
        config = load_config(config_path, repo=repo)
        names = [n for n in args.agents.split(",") if n]
        if not names:  # by default one session of the implementer agent, if it is installed and speaks ACP
            impl = config.role_name("implementer")
            if impl in config.agents and config.agents[impl].acp and config.available(impl):
                names = [impl]
        specs = asyncio.run(specs_from_config(config, repo, names, config_path=config_path, db_path=store.path)) if names else []

    OrchestraApp(store, Controller(store, specs), config=config, repo=None if args.demo else repo,
                 config_path=config_path).run()


if __name__ == "__main__":
    main()
