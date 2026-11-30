"""`orchestra clean`: remove leftover worktrees and merged orchestra/* branches, never lose work by default."""

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from orchestra.cleanup import clean
from orchestra.cli import main as cli_main
from orchestra.ledger import start_session
from orchestra.worktree import create_worktree, git


async def _branches(repo: Path) -> set[str]:
    return set((await git(["for-each-ref", "--format=%(refname:short)", "refs/heads"], repo)).split())


async def _setup(repo: Path):
    merged = await create_worktree(repo, name="merged")
    dirty = await create_worktree(repo, name="dirty")
    (dirty.path / "new.txt").write_text("wip\n")
    unmerged = await create_worktree(repo, name="unmerged")
    (unmerged.path / "f.txt").write_text("x\n")
    await git(["add", "-A"], unmerged.path)
    await git(["commit", "-q", "-m", "work"], unmerged.path)
    await git(["branch", "orchestra/run-old"], repo)
    await git(["branch", "mine"], repo)
    return merged, dirty, unmerged


async def test_dry_run_changes_nothing(git_repo):
    merged, dirty, unmerged = await _setup(git_repo)
    before = await _branches(git_repo)
    rep = await clean(git_repo, min_age_s=0)
    assert set(rep.removed) == {merged.branch, "orchestra/run-old"}
    assert "uncommitted" in rep.kept[dirty.branch] and "unmerged" in rep.kept[unmerged.branch]
    assert "mine" not in rep.removed and "mine" not in rep.kept
    assert await _branches(git_repo) == before and merged.path.exists()


async def test_apply_removes_only_safe_items(git_repo):
    merged, dirty, unmerged = await _setup(git_repo)
    await clean(git_repo, apply=True, min_age_s=0)
    left = await _branches(git_repo)
    assert merged.branch not in left and "orchestra/run-old" not in left and not merged.path.exists()
    assert {dirty.branch, unmerged.branch, "mine", "main"} <= left
    assert dirty.path.exists() and unmerged.path.exists()


async def test_force_removes_unmerged_and_dirty(git_repo):
    merged, dirty, unmerged = await _setup(git_repo)
    await clean(git_repo, apply=True, force=True, min_age_s=0)
    assert await _branches(git_repo) == {"main", "mine"}
    assert not dirty.path.exists() and not unmerged.path.exists()


async def test_recent_worktrees_are_kept_even_with_force(git_repo):
    wt = await create_worktree(git_repo, name="running")
    rep = await clean(git_repo, apply=True, force=True)  # default minimum age: a live worker may own it
    assert "recent" in rep.kept[wt.branch] and wt.path.exists()


async def test_checked_out_branch_and_foreign_worktree_are_never_removed(git_repo, tmp_path):
    outside = tmp_path / "outside"
    await git(["worktree", "add", "-q", "-b", "orchestra/outside", str(outside)], git_repo)
    await git(["checkout", "-q", "-b", "orchestra/current"], git_repo)
    rep = await clean(git_repo, apply=True, force=True, min_age_s=0)
    assert {"orchestra/outside", "orchestra/current"} <= set(rep.kept) and outside.exists()


def test_cli_dry_run_then_apply(git_repo, capsys):
    subprocess.run(["git", "branch", "orchestra/run-old"], cwd=git_repo, check=True)
    assert cli_main(["clean", "--repo", str(git_repo), "--min-age", "0"]) == 0
    out = capsys.readouterr().out
    assert "orchestra/run-old" in out and "--apply" in out
    assert cli_main(["clean", "--repo", str(git_repo), "--min-age", "0", "--apply"]) == 0
    left = subprocess.run(["git", "branch", "--list", "orchestra/*"], cwd=git_repo, capture_output=True, text=True)
    assert left.stdout.strip() == ""


def test_budget_without_limit_says_so(git_repo, capsys):
    start_session(git_repo, 0)
    assert cli_main(["ledger", "budget", "--repo", str(git_repo)]) == 0
    out = capsys.readouterr().out
    assert "no limit" in out and "of 0.00" not in out


async def test_locked_worktree_does_not_stop_the_rest(git_repo):
    locked = await create_worktree(git_repo, name="a-locked")
    await git(["worktree", "lock", str(locked.path)], git_repo)
    await git(["branch", "orchestra/z-old"], git_repo)
    rep = await clean(git_repo, apply=True, min_age_s=0)
    assert rep.removed == ["orchestra/z-old"] and rep.kept[locked.branch].startswith("error")


def test_cli_outside_a_repo_fails_cleanly(tmp_path, capsys):
    assert cli_main(["clean", "--repo", str(tmp_path)]) == 1
    assert "clean failed" in capsys.readouterr().err


@contextmanager
def _process_in(directory: Path):
    """A live process whose working directory is `directory`, like an idle agent session."""
    proc = subprocess.Popen([sys.executable, "-c", "print('up', flush=True); import time; time.sleep(60)"],
                            cwd=directory, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "up"
        yield proc
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


async def test_worktree_with_a_live_process_is_kept_even_with_force(git_repo):
    wt = await create_worktree(git_repo, name="agent")
    with _process_in(wt.path) as proc:
        for apply in (False, True):
            rep = await clean(git_repo, apply=apply, force=True, min_age_s=0)
            assert "in use" in rep.kept[wt.branch] and str(proc.pid) in rep.kept[wt.branch]
            assert wt.branch not in rep.removed and wt.path.exists()
    rep = await clean(git_repo, apply=True, min_age_s=0)
    assert wt.branch in rep.removed and not wt.path.exists()


async def test_process_in_a_subdirectory_counts_but_a_sibling_prefix_does_not(git_repo):
    wt = await create_worktree(git_repo, name="agent")
    sub = wt.path / "pkg"
    sub.mkdir()
    sibling = wt.path.parent / (wt.path.name + "-other")
    sibling.mkdir()
    with _process_in(sibling):
        assert wt.branch in (await clean(git_repo, force=True, min_age_s=0)).removed
    with _process_in(sub):
        assert "in use" in (await clean(git_repo, force=True, min_age_s=0)).kept[wt.branch]
