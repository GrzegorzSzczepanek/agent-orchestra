import sys
from pathlib import Path

from orchestra.config import Config
from orchestra.delegate import delegate


async def test_agent_state_files_do_not_reach_the_diff(git_repo: Path):
    files = {"new.py": "x = 1\n", "web/.commandcode/taste/taste.md": "x", ".commandcode/a.json": "{}"}
    res = await delegate(Config(agents={}, roles={"implementer": "fake"}), git_repo, "x", worker="fake",
                         fake_files=files, test_cmd=f"{sys.executable} -c pass", red_check=False)
    assert res.status == "ok", res.error
    assert "new.py" in res.diff and ".commandcode" not in res.diff
    assert not (Path(res.worktree) / ".commandcode").exists()
    assert not (Path(res.worktree) / "web" / ".commandcode").exists()


async def test_tracked_agent_files_are_left_alone(git_repo: Path):
    from orchestra.worktree import git, remove_byproducts

    tracked = git_repo / ".commandcode" / "settings.json"
    tracked.parent.mkdir()
    tracked.write_text("{}")
    await git(["add", "-f", ".commandcode/settings.json"], git_repo)
    await remove_byproducts(git_repo)
    assert tracked.exists()
