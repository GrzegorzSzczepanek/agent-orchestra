"""The worker must not edit the tests that judge it."""

import sys
from pathlib import Path

from orchestra.config import Config
from orchestra.delegate import delegate
from orchestra.plan import PlanTask, protected_paths
from orchestra.scheduler import RunOptions, build_prompt, run_plan
from orchestra.store import EventStore
from orchestra.worktree import git

CFG = Config(agents={}, roles={"implementer": "fake", "planner": "fake", "reviewer": "fake"})
TEST = "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
FIXED = "def add(a, b):\n    return a + b\n"
CHEAT = "def test_add():\n    assert True\n"


async def _commit_test(repo: Path) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(TEST)
    (repo / "conftest.py").write_text("")
    await git(["add", "-A"], repo)
    await git(["commit", "-q", "-m", "red test"], repo)


def mk(**kw) -> PlanTask:
    data = {"id": "fix", "description": "fix add", "files": ["app.py"], "acceptance": ["add works"],
            "test_cmd": f"{sys.executable} -m pytest -q tests/test_app.py"}
    return PlanTask(**{**data, **kw})


async def test_protected_paths_from_spec_files_and_test_cmd(git_repo):
    await _commit_test(git_repo)
    assert protected_paths(mk(), git_repo) == ["tests/test_app.py"]
    assert protected_paths(mk(spec_files=["conftest.py"]), git_repo) == ["conftest.py", "tests/test_app.py"]
    node = mk(test_cmd="python3 -m pytest -q tests/test_app.py::test_add")
    assert protected_paths(node, git_repo) == ["tests/test_app.py"]
    in_cwd = mk(test_cmd="python3 -m pytest -q test_app.py", cwd="tests")
    assert protected_paths(in_cwd, git_repo) == ["tests/test_app.py"]


async def test_test_file_the_worker_is_asked_to_write_is_not_protected(git_repo):
    await _commit_test(git_repo)
    assert protected_paths(mk(files=["app.py", "tests/test_app.py"]), git_repo) == []
    # an explicit spec file stays protected even when it is also listed in files
    both = mk(files=["tests/test_app.py"], spec_files=["tests/test_app.py"])
    assert protected_paths(both, git_repo) == ["tests/test_app.py"]
    assert protected_paths(mk(test_cmd="python3 -m pytest -q tests/test_missing.py"), git_repo) == []


async def test_delegate_rejects_edited_and_deleted_protected_files(git_repo):
    await _commit_test(git_repo)
    cmd = f"{sys.executable} -m pytest -q tests/test_app.py"
    res = await delegate(CFG, git_repo, "p", test_cmd=cmd, worker="fake", fake_files={"tests/test_app.py": CHEAT},
                         protected=["tests/test_app.py"], keep_worktree=False)
    assert res.status == "protected_modified"
    assert "tests/test_app.py" in res.error and res.test_exit_code is None and "assert True" in res.diff


async def test_delegate_accepts_a_real_fix(git_repo):
    await _commit_test(git_repo)
    cmd = f"{sys.executable} -m pytest -q tests/test_app.py"
    res = await delegate(CFG, git_repo, "p", test_cmd=cmd, worker="fake", fake_files={"app.py": FIXED},
                         protected=["tests/test_app.py"], keep_worktree=False)
    assert res.status == "ok", res.error


def test_prompt_names_protected_files():
    prompt = build_prompt(mk(), protected=["tests/test_app.py"])
    assert "Do not modify" in prompt and "tests/test_app.py" in prompt
    assert "Do not modify" not in build_prompt(mk())


async def test_scheduler_passes_protected_files_to_the_worker(git_repo, monkeypatch):
    await _commit_test(git_repo)
    seen = {}

    async def fake_delegate(*a, **kw):
        from orchestra.delegate import DelegateResult

        seen["protected"], seen["prompt"] = kw["protected"], a[2]
        return DelegateResult(status="tests_failed")

    monkeypatch.setattr("orchestra.scheduler.delegate", fake_delegate)
    plan = {"goal": "g", "tasks": [mk().model_dump()]}
    from orchestra.plan import Plan

    await run_plan(Plan.model_validate(plan), CFG, git_repo, EventStore(":memory:"),
                   RunOptions(max_failures=1, escalate=False))
    assert seen["protected"] == ["tests/test_app.py"]
    assert "Do not modify" in seen["prompt"]
