"""`orchestra clean`: remove leftover orchestra/* branches and their worktrees, never lose work by default."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from .worktree import GitError, git, run


@dataclass
class CleanReport:
    removed: list[str] = field(default_factory=list)  # branch names removed (or that would be removed without apply)
    kept: dict[str, str] = field(default_factory=dict)  # branch name -> reason


async def _worktree_branches(repo: Path) -> dict[str, str]:
    """Map branch name -> worktree path from `git worktree list --porcelain`."""
    out = await git(["worktree", "list", "--porcelain"], repo)
    result: dict[str, str] = {}
    path: str | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch ") and path:
            ref = line[len("branch "):]
            if ref.startswith("refs/heads/"):
                result[ref[len("refs/heads/"):]] = path
    return result


async def _is_ancestor(branch: str, head: str, repo: Path) -> bool:
    code, _, _ = await run(["git", "merge-base", "--is-ancestor", branch, head], repo)
    return code == 0


def _live_processes() -> list[tuple[int, Path]]:
    """Snapshot of (pid, resolved cwd) for every process whose cwd we can read."""
    found: list[tuple[int, Path]] = []
    for proc in psutil.process_iter(["pid", "cwd"]):
        try:
            cwd = proc.info.get("cwd")
            if cwd is None:  # access denied, unknown cwd
                continue
            found.append((proc.info["pid"], Path(cwd).resolve()))
        except psutil.Error:  # a single process gone or not accessible must not stop the scan
            continue
    return found


def _pids_in(worktree: Path, processes: list[tuple[int, Path]]) -> list[int]:
    """PIDs working in the worktree or inside it, matched by resolved path components."""
    resolved = worktree.resolve()
    return sorted(pid for pid, cwd in processes if cwd == resolved or resolved in cwd.parents)


async def clean(repo: str | Path, *, apply: bool = False, force: bool = False,
                min_age_s: float = 3600) -> CleanReport:
    """Collect (and with apply=True remove) leftover local orchestra/* branches.

    Only local branches under orchestra/ are considered. A branch is kept when it is checked out
    in the main worktree, its worktree lives outside .orchestra/worktrees, a live process works in
    its worktree, its worktree directory is younger than min_age_s, it has uncommitted changes, or
    it is not an ancestor of HEAD. force overrides only the last two; a worktree in use is always
    kept. Removal is `git worktree remove --force` + `git branch -D`.
    """
    repo = Path(repo).resolve()
    if apply:
        await git(["worktree", "prune"], repo)
    current = (await git(["rev-parse", "--abbrev-ref", "HEAD"], repo)).strip()
    worktrees = await _worktree_branches(repo)
    root = os.path.realpath(repo / ".orchestra" / "worktrees")
    all_branches = (await git(["for-each-ref", "--format=%(refname:short)", "refs/heads"], repo)).split()
    now = time.time()
    processes = _live_processes()
    report = CleanReport()
    for branch in all_branches:
        if not branch.startswith("orchestra/"):
            continue
        if branch == current:
            report.kept[branch] = "checked out in the main worktree"
            continue
        wt_path = worktrees.get(branch)
        if wt_path is not None:
            real = os.path.realpath(wt_path)
            if not real.startswith(root + os.sep):
                report.kept[branch] = "outside .orchestra/worktrees"
                continue
            if not os.path.isdir(real):
                wt_path = None  # stale worktree entry, only the branch remains
            elif pids := _pids_in(Path(real), processes):
                report.kept[branch] = f"in use by process {', '.join(map(str, pids))}"
                continue
            elif now - os.path.getmtime(real) < min_age_s:
                report.kept[branch] = f"recent (worktree younger than {min_age_s:g}s)"
                continue
            elif (await git(["status", "--porcelain"], real)).strip() and not force:
                report.kept[branch] = "uncommitted changes"
                continue
        if not force and not await _is_ancestor(branch, "HEAD", repo):
            report.kept[branch] = "unmerged (not an ancestor of HEAD)"
            continue
        if apply:
            try:
                if wt_path is not None:
                    await git(["worktree", "remove", "--force", wt_path], repo)
                await git(["branch", "-D", branch], repo)
            except GitError as exc:  # one broken entry (e.g. a locked worktree) must not stop the rest
                report.kept[branch] = f"error: {str(exc)[:200]}"
                continue
        report.removed.append(branch)
    return report
