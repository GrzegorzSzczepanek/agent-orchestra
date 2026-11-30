"""Conversation with roles (planner, reviewer) via headless mode or ACP: returns the reply text."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Awaitable, Callable

from .acp_client import AgentSession, reject_all
from .commandcode import mask_secrets, parse_headless_output
from .config import Config
from .council import make_council_reviewer
from .delegate import DelegateResult
from .plan import PlanTask
from .scheduler import Reviewer, Verdict
from .store import EventStore
from .worktree import git, run, safe_env

Ask = Callable[[str], Awaitable[str]]


class AskError(RuntimeError):
    pass


def headless_ask(
    config: Config,
    role: str,
    repo: str | Path,
    *,
    agent: str = "",
    model: str = "",
    timeout_s: float = 600,
    store: EventStore | None = None,
) -> Ask:
    """Question to a role's agent via its headless command (e.g. `claude -p ... --output-format json`).

    With `agent` the question goes to that agent by name instead of the role's agent (used by the
    review council); the role_attempt event keeps the role and adds the agent name.
    A reviewer gets the diff in its prompt and runs in a throwaway git directory: some agent CLIs auto approve
    writes, which must never happen in the user's checkout. Other roles (planner) run in the repository.
    When a store is passed, each call is written to SQLite as `role_attempt` with tokens and cost,
    so the cost table also covers the planner and reviewer.
    """
    if agent:
        if agent not in config.agents:
            raise ValueError(f"unknown agent {agent!r}, known agents: {', '.join(config.agents)}")
        agent_cfg = config.agents[agent]
    else:
        agent_cfg = config.agent_for_role(role)

    def log(status: str, hr=None) -> None:
        if store is None:
            return
        usage = (hr.usage if hr else {}) or {}
        store.add_event(f"role:{role}", "role_attempt", {"role": role, "agent": agent_cfg.name, "status": status,
                         "cache_read": int(usage.get("cache_read", 0)),
                         "cache_write": int(usage.get("cache_write", 0))},
                        tokens_in=int(usage.get("tokens_in", 0)), tokens_out=int(usage.get("tokens_out", 0)),
                        cost=float(hr.cost_usd if hr else 0.0))

    async def ask(prompt: str) -> str:
        argv = agent_cfg.headless_argv(prompt, model or None)
        try:
            with tempfile.TemporaryDirectory(prefix="orchestra-review-") as scratch:
                cwd: str | Path = repo
                if role == "reviewer":
                    await git(["init", "-q"], scratch)
                    cwd = scratch
                code, out, err = await run(argv, cwd, timeout=timeout_s, env=safe_env(agent_cfg.env_passthrough))
        except FileNotFoundError as exc:
            log("worker_not_found")
            raise AskError(f"missing binary {argv[0]} for role {role}") from exc
        hr = parse_headless_output(out)
        if code != 0 or hr.subtype == "error" or hr.is_error:
            log("error", hr)
            raise AskError(mask_secrets(f"role {role} returned an error (code {code}): {hr.error or err.strip()[-400:]}"))
        log("ok", hr)
        return hr.final_text if hr.found_result else out

    return ask


def acp_ask(config: Config, role: str, repo: str | Path, store: EventStore) -> Ask:
    """Question to a role's agent via ACP (new session per question, permissions rejected by default)."""
    agent = config.agent_for_role(role)

    async def ask(prompt: str) -> str:
        async with AgentSession(f"{role}", agent.acp, str(repo), store, permission_handler=reject_all,
                                env=agent.acp_env() or None) as session:
            return (await session.prompt(prompt)).text

    return ask


async def repo_files(repo: str | Path, limit: int = 200) -> str:
    out = await git(["ls-files"], repo)
    lines = out.splitlines()
    more = f"\n... (+{len(lines) - limit} files)" if len(lines) > limit else ""
    return "\n".join(lines[:limit]) + more


REVIEW_PROMPT = """Review this patch for task `{id}`.
Task: {description}
Acceptance criteria:
{acceptance}

Patch:
{diff}

Reply with exactly `APPROVE` if it is correct and minimal, otherwise `CHANGES: ` followed by concrete, short remarks."""


def parse_verdict(reply: str) -> Verdict:
    """APPROVE at the start or end of the reply is an approval (models like to add a preamble before the verdict).

    A `CHANGES:` occurrence wins: everything after it is remarks. A missing verdict counts as remarks.
    """
    lines = [ln.strip(" \t*`_.!") for ln in reply.splitlines() if ln.strip()]
    idx = reply.upper().find("CHANGES:")
    if idx >= 0:
        return Verdict(False, reply[idx + len("CHANGES:"):].strip() or reply)
    if lines and (lines[0].upper().startswith("APPROVE") or lines[-1].upper().endswith("APPROVE")):
        return Verdict(True)
    return Verdict(False, reply)


def make_reviewer(ask: Ask) -> Callable[[PlanTask, DelegateResult], Awaitable[Verdict]]:
    async def review(task: PlanTask, result: DelegateResult) -> Verdict:
        prompt = REVIEW_PROMPT.format(id=task.id, description=task.description,
                                      acceptance="\n".join(f"- {a}" for a in task.acceptance),
                                      diff=result.diff[-12000:])
        return parse_verdict((await ask(prompt)).strip())

    return review


def council_reviewer(config: Config, names: list[str], repo: str | Path, *,
                     store: EventStore | None = None, timeout_s: float = 600) -> Reviewer:
    """A review council: every named agent reviews the diff independently (headless), remarks are merged.

    Unknown names and agents whose binary is not installed raise a ValueError naming them.
    """
    bad = [n for n in names if n not in config.agents or not config.agents[n].is_available()]
    if bad:
        raise ValueError(f"unknown or not installed council members: {', '.join(bad)} "
                         f"(agents: {', '.join(config.agents)})")
    members = {name: make_reviewer(headless_ask(config, "reviewer", repo, agent=name,
                                                store=store, timeout_s=timeout_s))
               for name in names}
    return make_council_reviewer(members)
