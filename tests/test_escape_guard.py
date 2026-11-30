"""A worker that writes into the main checkout (by absolute path) must be caught."""

import sys
from pathlib import Path

from orchestra.config import AgentConfig, Config
from orchestra.delegate import delegate
from orchestra.plan import PlanTask
from orchestra.scheduler import build_prompt


def cfg(script: str, *args: str) -> Config:
    agent = AgentConfig(name="w", headless=(sys.executable, "-c", script, *args, "{task}"))
    return Config(agents={"w": agent}, roles={"implementer": "w"})


WRITE = "import sys,pathlib; p=pathlib.Path(sys.argv[1]); p.write_text('x = 1\\n'); print('file_write: ' + str(p))"
SILENT = "import sys,pathlib; pathlib.Path(sys.argv[1]).write_text('x = 1\\n'); print('done')"


async def test_write_into_main_checkout_is_rejected_and_not_reverted(git_repo):
    target = git_repo / "app.py"
    res = await delegate(cfg(WRITE, str(target)), git_repo, "p", worker="w", test_cmd=f"{sys.executable} -c pass",
                         keep_worktree=False)
    assert res.status == "escaped_worktree"
    assert "app.py" in res.error and res.test_exit_code is None
    assert target.read_text() == "x = 1\n"  # never revert: it could be the user's own work


async def test_new_file_in_main_checkout_is_detected(git_repo):
    res = await delegate(cfg(WRITE, str(git_repo / "new.py")), git_repo, "p", worker="w", keep_worktree=False)
    assert res.status == "escaped_worktree" and "new.py" in res.error


async def test_already_dirty_file_changed_again_is_detected(git_repo):
    (git_repo / "app.py").write_text("user edit\n")
    res = await delegate(cfg(WRITE, str(git_repo / "app.py")), git_repo, "p", worker="w", keep_worktree=False)
    assert res.status == "escaped_worktree"


async def test_changes_the_worker_never_mentioned_are_not_blamed_on_it(git_repo):
    # e.g. the user edits a file while the worker runs
    res = await delegate(cfg(SILENT, str(git_repo / "notes.txt")), git_repo, "p", worker="w", keep_worktree=False)
    assert res.status == "ok"


async def test_writing_inside_the_worktree_is_fine(git_repo):
    res = await delegate(cfg(WRITE, "inside.py"), git_repo, "p", worker="w", keep_worktree=False)
    assert res.status == "ok", res.error
    assert "inside.py" in res.diff


def test_prompt_demands_relative_paths():
    task = PlanTask(id="a", description="d", acceptance=["x"], test_cmd="true")
    assert "relative paths" in build_prompt(task)
