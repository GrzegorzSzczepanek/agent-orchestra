"""Delegating a task to a worker in an isolated worktree.

The "fake" worker writes files from `fake_files` and is used for tests without installed agents.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .commandcode import (HeadlessResult, fresh_tokens, mask_secrets, parse_headless_output, parse_vibe_export,
                         status_for_exit_code, turn_usage)
from .config import Config, ModelRequired
from .worktree import (IdleTimeout, StopWorker, Worktree, create_worktree, diff, git, remove_byproducts,
                      remove_worktree, run, safe_env)


@dataclass
class DelegateResult:
    # ok | tests_failed | worker_failed | worker_not_found | timeout | config_error | protected_modified | escaped_worktree
    # statuses from worker exit codes: max_turns | insufficient_credits | auth_failed | rate_limited |
    # connection_error | server_error | permission_denied | no_response | interrupted
    status: str
    worktree: str = ""
    branch: str = ""
    worker: str = ""
    worker_exit_code: int | None = None
    worker_text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)  # tokens_in, tokens_out, cache_read, cache_write
    cost_usd: float = 0.0
    session_id: str = ""
    test_cmd: str = ""
    test_exit_code: int | None = None
    test_output: str = ""
    diff: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_command_code_output(stdout: str) -> tuple[str, dict[str, Any], str]:
    """Backward compatibility: (finalText, usage, subtype). Details in commandcode.parse_headless_output."""
    hr = parse_headless_output(stdout)
    if not hr.found_result:
        return stdout[-2000:], {}, ""
    return hr.final_text, hr.usage, hr.subtype


def _tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else "...\n" + text[-limit:]


_LIMIT_STOP = re.compile(r"Stopped:\s*(turn_limit|token_limit|price_limit|deadline)\b")


def _norm_rel(p: str) -> str:
    """Normalize a repo-relative path for comparison: posix separators, no leading './'."""
    p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _missing_test_binary(test_cmd: str, workdir: Path) -> str:
    """Name of the first command in test_cmd if it cannot be run (otherwise an empty string)."""
    try:
        parts = shlex.split(test_cmd)
    except ValueError:
        return ""  # bad quoting will show up on the actual run
    if not parts:
        return ""
    exe = parts[0]
    if "/" in exe:
        path = Path(exe) if Path(exe).is_absolute() else workdir / exe
        return "" if path.is_file() and os.access(path, os.X_OK) else exe
    return "" if shutil.which(exe) else exe


async def _snapshot_checkout(repo: Path) -> dict[str, tuple[str, str | None]]:
    """Snapshot of the main checkout: for every `git status --porcelain -z --untracked-files=all` path
    (relative to repo) the status code plus a hash of the file content. Paths under .orchestra/ are ignored."""
    out = await git(["status", "--porcelain", "-z", "--untracked-files=all"], repo)
    snap: dict[str, tuple[str, str | None]] = {}
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry:
            continue
        status, rel = entry[:2], _norm_rel(entry[3:])
        if status[0] in "RC":  # rename/copy: the source path is a separate NUL-terminated field
            i += 1
        if rel == ".orchestra" or rel.startswith(".orchestra/"):
            continue
        try:
            digest: str | None = hashlib.sha256((repo / rel).read_bytes()).hexdigest()
        except OSError:
            digest = None
        snap[rel] = (status, digest)
    return snap


def _escaped_paths(before: dict[str, tuple[str, str | None]], after: dict[str, tuple[str, str | None]],
                   output: str, repo: str | Path) -> list[str]:
    """Paths whose snapshot entry changed AND whose absolute path (under str(repo) and repo.resolve())
    occurs in the worker's raw output. Changes the worker never mentioned are not blamed on it."""
    roots = {str(Path(repo)), str(Path(repo).resolve())}
    escaped = []
    for rel in sorted(set(before) | set(after)):
        if before.get(rel) == after.get(rel):
            continue
        if any(str(Path(root) / rel) in output for root in roots):
            escaped.append(rel)
    return escaped


async def delegate(
    config: Config,
    repo: str | Path,
    prompt: str,
    *,
    test_cmd: str = "",
    worker: str = "",
    model: str = "",
    base: str = "HEAD",
    timeout_s: float = 900,
    idle_timeout_s: float | None = None,
    token_limit: int = 0,
    keep_worktree: bool = True,
    fake_files: dict[str, str] | None = None,
    cwd: str = "",
    on_line: Callable[[str], None] | None = None,
    red_check: bool = False,
    protected: list[str] | None = None,
) -> DelegateResult:
    """Creates a worktree, runs the worker headless, runs test_cmd and returns the diff."""
    worker = worker or config.role_name("implementer")
    wt: Worktree = await create_worktree(repo, name=prompt, base=base)
    res = DelegateResult(status="ok", worktree=str(wt.path), branch=wt.branch, worker=worker, test_cmd=test_cmd)
    workdir = (wt.path / cwd).resolve() if cwd else wt.path
    try:
        if cwd and (wt.path.resolve() not in workdir.parents or not workdir.is_dir()):
            res.status, res.error = "worker_failed", f"cwd {cwd!r} is not a directory in the repo (at HEAD)"
            return res
        missing = _missing_test_binary(test_cmd, workdir)
        if missing:  # better to stop immediately than burn worker tokens on a task that cannot be verified
            res.status = "config_error"
            res.error = (f"test_cmd: command not found {missing!r} (PATH or directory {cwd or '.'} in the worktree). "
                         "Install it, give the full path or fix test_cmd.")
            return res
        if red_check and test_cmd:
            # the test must fail before the worker's changes; otherwise the task is empty or the test verifies nothing
            try:
                rcode, rout, rerr = await run(shlex.split(test_cmd), workdir, timeout=timeout_s,
                                              env=safe_env(config.test_env_passthrough))
            except asyncio.TimeoutError:
                res.status, res.error = "timeout", f"red check: test_cmd exceeded {timeout_s}s"
                return res
            if rcode == 0:
                res.status = "red_check_failed"
                res.test_exit_code, res.test_output = rcode, _tail(mask_secrets(rout + rerr))
                res.error = ("red check: test_cmd already passes before the worker's changes, so the task is empty or "
                             "the test verifies nothing. Fix the test or set expect_red=false.")
                return res
        if worker == "fake":
            for rel, content in (fake_files or {}).items():
                target = (wt.path / rel).resolve()
                if wt.path.resolve() not in target.parents:
                    raise ValueError(f"Path outside the worktree: {rel}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            res.worker_exit_code = 0
            res.worker_text = "fake worker"
        else:
            agent = config.agents.get(worker)
            if agent is None:
                res.status, res.error = "worker_failed", f"Unknown worker: {worker}"
                return res
            # outside the worktree: the export must not end up in the diff
            export_dir = tempfile.mkdtemp(prefix="orchestra-vibe-") if "{export_dir}" in agent.headless else ""
            try:
                try:
                    argv = agent.headless_argv(prompt, model or None, export_dir=export_dir)
                except ModelRequired as exc:
                    res.status, res.error = "config_error", str(exc)
                    return res
                turns_usage: dict[str, int] = {"tokens_in": 0, "tokens_out": 0, "cache_read": 0, "cache_write": 0}

                def on_worker_line(line: str) -> None:
                    if on_line is not None:
                        on_line(line)
                    u = turn_usage(line)
                    if u is not None:
                        for key in turns_usage:
                            turns_usage[key] += u.get(key, 0)
                    if token_limit > 0 and fresh_tokens(turns_usage) >= token_limit:
                        raise StopWorker(f"token limit {token_limit} reached ({fresh_tokens(turns_usage)} fresh tokens so far)")

                before_snap = await _snapshot_checkout(Path(repo).resolve())
                try:
                    code, out, err = await run(argv, workdir, timeout=timeout_s, on_line=on_worker_line,
                                               env=safe_env(agent.env_passthrough),
                                               idle_timeout=idle_timeout_s if agent.streams_output else None)
                except StopWorker as exc:
                    res.status, res.error, res.usage = "over_budget", str(exc), turns_usage
                    return res
                except FileNotFoundError:
                    res.status, res.error = "worker_not_found", f"Missing binary: {argv[0]}"
                    return res
                except IdleTimeout:
                    res.status, res.error = "timeout", f"Worker stalled: no output for {idle_timeout_s:g}s, killed"
                    return res
                except asyncio.TimeoutError:
                    res.status, res.error = "timeout", f"Worker exceeded {timeout_s}s"
                    return res
                # a worker that edited the main checkout through absolute paths escaped its worktree;
                # never revert anything there, just reject the result
                escaped = _escaped_paths(before_snap, await _snapshot_checkout(Path(repo).resolve()),
                                         out + "\n" + err, repo)
                if escaped:
                    res.status = "escaped_worktree"
                    res.worker_exit_code = code
                    res.error = ("Escaped the worktree, touched the main checkout: " + ", ".join(escaped) +
                                 ". Use relative paths inside your working directory only; never read, write or cd "
                                 "into any other checkout of this repository.")
                    return res
                res.worker_exit_code = code
                hr: HeadlessResult = parse_headless_output(out)
                if hr.found_result:
                    res.worker_text = _tail(mask_secrets(hr.final_text))
                else:
                    res.worker_text = _tail(mask_secrets(out[-2000:]))
                res.usage, res.cost_usd, res.session_id = hr.usage, hr.cost_usd, hr.session_id
                if export_dir:
                    # vibe reports usage only in export.json, not in the streaming output
                    export_file = Path(export_dir) / "export.json"
                    if export_file.is_file():
                        usage, cost = parse_vibe_export(export_file.read_text(encoding="utf-8"))
                        if usage:
                            res.usage, res.cost_usd = usage, cost
                if code != 0:
                    res.status = status_for_exit_code(code)
                    if _LIMIT_STOP.search(out + "\n" + err):  # e.g. vibe exits 3 on "Stopped: turn_limit", not an auth error
                        res.status = "max_turns"
                elif hr.subtype == "max_turns":
                    res.status = "max_turns"
                elif hr.subtype == "error" or hr.is_error:
                    res.status = "worker_failed"
                if res.status != "ok":
                    res.error = _tail(mask_secrets(hr.error or err.strip() or hr.subtype or f"exit code {code}"))
            finally:
                if export_dir:
                    shutil.rmtree(export_dir, ignore_errors=True)

        if protected and res.status == "ok":
            # the worker must not edit the files that judge it (tests, specs): check before test_cmd runs
            await remove_byproducts(wt.path)
            await git(["add", "-A"], wt.path)
            changed_out = await git(["diff", "--cached", "--name-only", "--no-renames", "-z", wt.base], wt.path)
            changed = {p for p in changed_out.split("\0") if p}
            hit = sorted(changed & {_norm_rel(p) for p in protected})
            if hit:
                res.status = "protected_modified"
                res.error = ("Protected files must not be changed: " + ", ".join(hit) +
                             ". These files judge the task; change only the files the task asks for.")
        if test_cmd and res.status == "ok":
            tcode, tout, terr = await run(shlex.split(test_cmd), workdir, timeout=timeout_s,
                                          env=safe_env(config.test_env_passthrough))
            res.test_exit_code, res.test_output = tcode, _tail(mask_secrets(tout + terr))
            if tcode != 0:
                res.status = "tests_failed"
                res.error = _tail(mask_secrets(tout.strip() or terr.strip()), 600)  # last lines of the test output, so the failure is visible
        # the test run (and the red check) write bytecode into the worktree; drop it before the diff and the commit
        await remove_byproducts(wt.path)
        res.diff = await diff(wt)
        return res
    except Exception as exc:  # noqa: BLE001 - return the error to the MCP tool instead of aborting the server
        res.status, res.error = "worker_failed", f"{type(exc).__name__}: {exc}"
        return res
    finally:
        if not keep_worktree:
            await remove_worktree(repo, wt)
