"""Plan scheduler: parallel DAG execution of tasks by a worker with a test gate and escalation.

Task flow:
1. worker (implementer role, cheap model) runs in a separate worktree branched from the integration branch,
2. test gate (the task's test_cmd, run via delegate),
3. optionally up to `discussion_rounds` (0 to 2) diff review rounds by the reviewer role,
4. merge the task branch into the integration branch `orchestra/run-...` (dependent tasks start from its tip),
5. after `max_failures` consecutive failures, one attempt escalated to the planner role (strong model).
Token and cost budget per task come from the SQLite log (task_attempt events).
"""

from __future__ import annotations

import asyncio
import shlex
import uuid
from dataclasses import asdict, dataclass, field
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol, Sequence

from .config import Config
from .commandcode import fresh_tokens, summarize_frame
from .delegate import DelegateResult, delegate
from .notify import notify
from .plan import Plan, PlanTask, protected_paths
from .store import EventStore
from .ledger import budget_state, record_task
from .worktree import GitError, Worktree, create_worktree, git, remove_worktree, run, safe_env

# Worker statuses where retry and escalation make no sense (bad config, no access, no credits).
FATAL_STATUSES = {"config_error", "worker_not_found", "auth_failed", "insufficient_credits"}
# Statuses that end only this task, without retry and without stopping the rest of the run.
TASK_FATAL_STATUSES = {"red_check_failed"}
GIT_ID = ["-c", "user.name=orchestra", "-c", "user.email=orchestra@localhost"]


@dataclass
class RunOptions:
    parallel: int = 2  # 1 to 3
    max_failures: int = 2  # consecutive cheap worker failures before escalation
    escalate: bool = True
    escalate_role: str = "planner"
    hard_to_strong: bool = True  # "hard" tasks go straight to the strong model
    token_budget: int = 400_000  # fresh tokens (input without cache reads + output) per task, 0 disables the limit
    cost_budget_usd: float = 0.0  # cost per task, 0 disables (cost known only when the agent reports it)
    discussion_rounds: int = 0  # 0 to 2 review rounds after green tests
    worker: str = ""  # override for the implementer role
    model: str = ""
    timeout_s: float = 900
    idle_timeout_s: float = 180  # a worker that prints nothing this long is killed and the task retried (0 disables)
    red_check: bool = True  # test_cmd must fail before the worker's changes (PlanTask.expect_red=false disables it for a task)
    integration_test_cmd: str = ""  # full tests after each merge; on failure the merge is reverted; empty disables
    rate_limit_retries: int = 3  # waits with exponential backoff before a rate_limited attempt counts as a failure
    rate_limit_backoff_s: float = 30.0  # first wait; each next wait is 2x longer
    base: str = "HEAD"  # base of the integration worktree; a retry run passes the previous integration branch
    notify: bool = False  # desktop notification at the end of the run

    def __post_init__(self) -> None:
        self.parallel = max(1, min(3, int(self.parallel)))
        self.discussion_rounds = max(0, min(2, int(self.discussion_rounds)))
        self.max_failures = max(1, int(self.max_failures))
        self.rate_limit_retries = max(0, int(self.rate_limit_retries))


@dataclass
class Verdict:
    approved: bool
    feedback: str = ""


class Reviewer(Protocol):
    async def __call__(self, task: PlanTask, result: DelegateResult) -> Verdict: ...


Executor = Callable[[PlanTask, str, str, str], Awaitable[DelegateResult]]  # task, prompt, worker, base -> result


@dataclass
class Attempt:
    worker: str
    status: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    note: str = ""


@dataclass
class TaskOutcome:
    id: str
    status: str  # done | failed | blocked | skipped | over_budget
    attempts: list[Attempt] = field(default_factory=list)
    escalated: bool = False
    review_rounds: int = 0
    review_unresolved: bool = False
    branch: str = ""
    error: str = ""

    @property
    def tokens(self) -> int:
        return sum(a.tokens_in + a.tokens_out for a in self.attempts)


@dataclass
class RunReport:
    run_id: str
    integration_branch: str
    outcomes: dict[str, TaskOutcome]

    @property
    def ok(self) -> bool:
        return all(o.status == "done" for o in self.outcomes.values())

    def to_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "integration_branch": self.integration_branch, "ok": self.ok,
                "outcomes": {k: asdict(v) for k, v in self.outcomes.items()}}

    def render(self) -> str:
        lines = [f"Run {self.run_id}, integration branch: {self.integration_branch}"]
        for o in self.outcomes.values():
            extras = []
            if o.escalated:
                extras.append("escalated")
            if o.review_unresolved:
                extras.append("review remarks unresolved")
            extra = f" ({', '.join(extras)})" if extras else ""
            lines.append(f"  [{o.status}] {o.id}: {len(o.attempts)} attempts, {o.tokens} tokens{extra}"
                         + (f", {o.error}" if o.error else ""))
        return "\n".join(lines)


def build_prompt(task: PlanTask, feedback: str = "", previous_diff: str = "", escalated: bool = False,
                 protected: Sequence[str] = ()) -> str:
    parts = [f"Task `{task.id}`:\n{task.description}"]
    if task.files:
        parts.append("Files to touch: " + ", ".join(task.files))
    parts.append("Acceptance criteria:\n" + "\n".join(f"- {a}" for a in task.acceptance))
    parts.append(f"The change is accepted only when this command passes: {task.test_cmd}")
    parts.append("Verify your work with that command only. Do not run the full test suite: other tasks may be unfinished and it wastes time.")
    parts.append("Work only with relative paths inside the current directory; never read, write or cd into any other "
                 "checkout of this repository. Keep the change minimal. Do not commit.")
    if protected:
        parts.append("Do not modify these files: " + ", ".join(protected))
    if escalated:
        parts.append("Previous cheaper attempts failed, you are the escalation. Fix the root cause.")
    if feedback:
        parts.append("Feedback from the previous attempt:\n" + feedback)
    if previous_diff:
        parts.append("Previous patch (start fresh, reuse what was right):\n" + previous_diff[-3000:])
    return "\n\n".join(parts)


def _feedback(res: DelegateResult) -> str:
    bits = [f"status: {res.status}"]
    if res.error:
        bits.append(f"error: {res.error[-800:]}")
    if res.test_output:
        bits.append(f"test output (tail):\n{res.test_output[-1500:]}")
    return "\n".join(bits)


class Scheduler:
    def __init__(
        self,
        config: Config,
        repo: str | Path,
        store: EventStore,
        options: RunOptions | None = None,
        *,
        executor: Executor | None = None,
        reviewer: Reviewer | None = None,
    ):
        self.config, self.repo = config, Path(repo).resolve()
        self.store = store
        self.opt = options or RunOptions()
        self.run_id = uuid.uuid4().hex[:8]
        self._executor = executor
        self.reviewer = reviewer
        self._merge_lock = asyncio.Lock()
        self._integ: Worktree | None = None
        self._abort = asyncio.Event()
        self._plan: Plan | None = None
        self._attempt_no: dict[str, int] = {}
        self._hint_cursor: dict[str, int] = {}

    # --- helper config ---
    def _worker(self) -> str:
        return self.opt.worker or self.config.role_name("implementer")

    def _strong(self) -> str:
        return self.config.role_name(self.opt.escalate_role)

    def _step_logger(self, task: PlanTask, worker: str) -> Callable[[str], None]:
        """Worker stdout lines -> worker_step events (agent task:<id>), shown live in the TUI."""
        def log(line: str) -> None:
            step = summarize_frame(line)
            if step is not None:
                self.store.add_event(f"task:{task.id}", "worker_step",
                                     {"run_id": self.run_id, "task_id": task.id, "worker": worker,
                                      "attempt": self._attempt_no.get(task.id, 1), "step": step[0], "text": step[1]})
        return log

    async def _default_executor(self, task: PlanTask, prompt: str, worker: str, base: str) -> DelegateResult:
        token_limit = 0
        if self.opt.token_budget:
            used = self.store.usage_for_task(self.run_id, task.id)
            token_limit = max(1, self.opt.token_budget - fresh_tokens(used))
        return await delegate(self.config, self.repo, prompt, test_cmd=task.test_cmd, worker=worker,
                              model=self.opt.model if worker == self._worker() else "", base=base,
                              token_limit=token_limit,
                              timeout_s=self.opt.timeout_s, idle_timeout_s=self.opt.idle_timeout_s or None,
                              keep_worktree=True, cwd=task.cwd,
                              on_line=self._step_logger(task, worker),
                              red_check=self.opt.red_check and task.expect_red,
                              protected=protected_paths(task, self.repo))

    # --- control from the TUI via the message inbox ---
    def _hints(self, task_id: str) -> str:
        """New user hints for the task (messages to task:<run>:<task>), each once."""
        to = f"task:{self.run_id}:{task_id}"
        new = self.store.inbox(to, self._hint_cursor.get(task_id, 0))
        if new:
            self._hint_cursor[task_id] = new[-1].id
        return "\n".join(m.body for m in new)

    async def _watch_control(self, running: dict[asyncio.Task[TaskOutcome], str]) -> None:
        """Every second checks for a cancel command for the run and kills the current tasks."""
        cursor = 0
        while True:
            await asyncio.sleep(1.0)
            for m in self.store.inbox(f"run:{self.run_id}", cursor):
                cursor = m.id
                if m.body.strip().lower() == "cancel":
                    self._abort.set()
                    self._log("run_cancel", {"by": m.from_agent})
                    for fut in list(running):
                        fut.cancel()
                    return

    def _log(self, kind: str, payload: dict[str, Any], **kw: Any) -> None:
        self.store.add_event("scheduler", kind, {"run_id": self.run_id, **payload}, **kw)

    # --- merge ---
    async def _integration_check(self) -> str:
        """Full tests on the integration branch. Returns "" when green, otherwise the output tail with a failure description."""
        assert self._integ is not None
        cmd = self.opt.integration_test_cmd.strip()
        if not cmd:
            return ""
        try:
            code, out, err = await run(shlex.split(cmd), self._integ.path, timeout=self.opt.timeout_s,
                                       env=safe_env(self.config.test_env_passthrough))
        except FileNotFoundError:
            return f"command not found from integration_test_cmd: {cmd}"
        except asyncio.TimeoutError:
            return f"integration_test_cmd exceeded {self.opt.timeout_s}s"
        return "" if code == 0 else ((out + err)[-1500:] or f"exit code {code}")

    async def _integrate(self, task: PlanTask, res: DelegateResult) -> tuple[str, str]:
        """Commit in the task's worktree and merge into the integration branch, then optionally full tests.

        Returns ("", "") or (status, error description): merge_conflict or integration_failed (merge reverted).
        """
        assert self._integ is not None
        wt_path = Path(res.worktree)
        try:
            await git(["add", "-A"], wt_path)
            await git([*GIT_ID, "commit", "-q", "--allow-empty", "-m", f"orchestra: {task.id}"], wt_path)
        except GitError as exc:
            return "merge_conflict", f"commit failed: {exc}"
        async with self._merge_lock:
            before = (await git(["rev-parse", "HEAD"], self._integ.path)).strip()
            try:
                await git([*GIT_ID, "merge", "--no-ff", "-q", "-m", f"orchestra: merged {task.id}", res.branch],
                          self._integ.path)
            except GitError as exc:
                try:
                    conflicted = (await git(["diff", "--name-only", "--diff-filter=U"], self._integ.path)).split()
                except GitError:
                    conflicted = []
                try:
                    await git(["merge", "--abort"], self._integ.path)
                except GitError:
                    pass
                files = f" in: {', '.join(conflicted[:8])}" if conflicted else ""
                return "merge_conflict", f"merge conflict{files} (tracked build files such as __pycache__ often cause this): {exc}"[:600]
            if self.opt.integration_test_cmd.strip():
                bad = await self._integration_check()
                self._log("integration_check", {"task_id": task.id, "ok": not bad, "output": bad[-800:]})
                if bad:
                    await git(["reset", "--hard", before], self._integ.path)
                    return "integration_failed", f"after merge full tests are red, merge reverted:\n{bad}"
        return "", ""

    async def _cleanup(self, res: DelegateResult | None) -> None:
        if res and res.worktree and Path(res.worktree).exists():
            wt = Worktree(Path(res.worktree), res.branch, "")
            try:
                await remove_worktree(self.repo, wt)
            except GitError:
                pass

    # --- single task ---
    async def _run_task(self, task: PlanTask) -> TaskOutcome:
        assert self._integ is not None
        out = TaskOutcome(id=task.id, status="failed")
        self._log("task_start", {"task_id": task.id, "difficulty": task.difficulty})
        executor = self._executor or self._default_executor
        cheap = self.config.worker_for_difficulty(task.difficulty) if not self.opt.worker else self._worker()
        strong = self._strong()
        escalated = False
        tier_strong = task.difficulty == "hard" and self.opt.hard_to_strong and bool(strong)
        tier_failures = 0
        rate_limit_used = 0  # waits already spent on rate_limited for this task, never reset (also across escalation)
        feedback, prev_diff = "", ""
        rounds_left = self.opt.discussion_rounds if self.reviewer else 0
        last: DelegateResult | None = None

        while True:
            if self._abort.is_set():
                out.status, out.error = "skipped", "aborted after a fatal worker error"
                break
            used = self.store.usage_for_task(self.run_id, task.id)
            if self.opt.token_budget and fresh_tokens(used) >= self.opt.token_budget:
                out.status, out.error = "over_budget", f"limit {self.opt.token_budget} tokens per task"
                break
            if self.opt.cost_budget_usd and used["cost"] >= self.opt.cost_budget_usd:
                out.status, out.error = "over_budget", f"cost limit {self.opt.cost_budget_usd} USD per task"
                break

            budget = budget_state(self.repo, self.store, self.config)
            if budget is not None and budget.exceeded:
                out.status, out.error = "over_budget", budget.message()
                break

            worker = strong if tier_strong else cheap
            await self._cleanup(last)
            hint = self._hints(task.id)
            if hint:
                feedback = (feedback + "\n" if feedback else "") + "Instruction from the user (follow it):\n" + hint
                self._log("hint_applied", {"task_id": task.id, "text": hint[:300]})
            self._attempt_no[task.id] = len(out.attempts) + 1
            agent_cfg = self.config.agents.get(worker)
            model = (self.opt.model if worker == self._worker() and self.opt.model else
                     (agent_cfg.resolve_model() if agent_cfg is not None else ""))
            prompt = build_prompt(task, feedback, prev_diff, escalated, protected=protected_paths(task, self.repo))
            self._log("attempt_start", {"task_id": task.id, "attempt": self._attempt_no[task.id], "worker": worker,
                                        "model": model, "escalated": escalated, "prompt": prompt[:8000],
                                        "streams": bool(agent_cfg and agent_cfg.streams_output)})
            res = await executor(task, prompt, worker, self._integ.branch)
            last = res
            tok_in, tok_out = int(res.usage.get("tokens_in", 0)), int(res.usage.get("tokens_out", 0))
            attempt = Attempt(worker, res.status, tok_in, tok_out, float(res.cost_usd))
            out.attempts.append(attempt)
            self.store.add_event(f"worker:{worker}", "task_attempt",
                                 {"run_id": self.run_id, "task_id": task.id, "attempt": len(out.attempts),
                                  "status": res.status, "escalated": escalated,
                                  "cache_read": int(res.usage.get("cache_read", 0)),
                                  "cache_write": int(res.usage.get("cache_write", 0)),
                                  "error": res.error[-800:], "test_cmd": res.test_cmd, "cwd": task.cwd,
                                  "test_exit_code": res.test_exit_code, "test_output": res.test_output[-3000:],
                                  "worker_text": res.worker_text[-1500:],
                                  "files": sorted({ln.split(" b/")[-1] for ln in res.diff.splitlines()
                                                   if ln.startswith("diff --git")})[:20]},
                                 tokens_in=tok_in, tokens_out=tok_out, cost=float(res.cost_usd))
            self.store.add_event(f"task:{task.id}", "worker_end",
                                 {"run_id": self.run_id, "task_id": task.id, "attempt": len(out.attempts),
                                  "status": res.status})

            status, feedback, prev_diff = res.status, "", ""
            if status == "ok":
                if rounds_left > 0 and self.reviewer is not None:
                    verdict = await self.reviewer(task, res)
                    out.review_rounds += 1
                    rounds_left -= 1
                    self.store.post_message("reviewer", f"implementer:{task.id}",
                                            "APPROVE" if verdict.approved else verdict.feedback, thread=task.id)
                    if not verdict.approved:
                        attempt.note = "review: remarks"
                        feedback, prev_diff = f"Reviewer: {verdict.feedback}", res.diff
                        if rounds_left == 0:
                            out.review_unresolved = True  # round limit: we accept green tests, remarks stay in the report
                        else:
                            continue
                merge_status, merge_err = await self._integrate(task, res)
                if not merge_status:
                    out.status, out.branch = "done", res.branch
                    break
                status, res.error = merge_status, merge_err
                if merge_status == "integration_failed":
                    res.test_output = merge_err[-1500:]
                attempt.status = status

            if status == "over_budget":
                out.status, out.error = "over_budget", res.error[:400]
                break

            if status in TASK_FATAL_STATUSES:
                out.status, out.error = "failed", f"{status}: {res.error}"[:400]
                break

            if status in FATAL_STATUSES:
                out.status, out.error = "failed", f"{status}: {res.error}"
                if worker == cheap:
                    self._abort.set()  # the same worker will fail on the next tasks, do not waste time
                break

            if status == "rate_limited" and self.opt.rate_limit_retries > 0:
                if rate_limit_used < self.opt.rate_limit_retries:
                    wait_s = self.opt.rate_limit_backoff_s * 2 ** rate_limit_used
                    rate_limit_used += 1
                    self._log("rate_limit_wait", {"task_id": task.id, "worker": worker, "wait_s": wait_s})
                    await asyncio.sleep(wait_s)
                    continue  # retried on the same worker, not counted as a tier failure
                give_up = True  # retries exhausted: rate_limited is final for this tier
            else:
                give_up = False

            feedback, prev_diff = _feedback(res), res.diff
            tier_failures += 1
            # a task that ran out of turns is too big for this worker: the same worker would burn the same tokens again
            limit = 1 if escalated or status == "max_turns" else self.opt.max_failures
            if tier_failures >= limit or give_up:
                if not tier_strong and self.opt.escalate and strong and strong != cheap:
                    tier_strong, escalated, tier_failures = True, True, 0
                    out.escalated = True
                    continue
                out.status, out.error = "failed", f"{status}: {res.error}"[:400]
                break

        try:  # a ledger failure must never change the task outcome
            record_task(self.store, self.config, self.repo, self.run_id, task,
                        "pending" if out.status == "done" else "rejected",
                        last.diff if out.status == "done" and last is not None else "")
        except Exception:  # noqa: BLE001
            pass
        await self._cleanup(last)  # on success the task branch is already merged into the integration branch
        self._log("task_end", {"task_id": task.id, "status": out.status, "attempts": len(out.attempts),
                               "escalated": out.escalated, "tokens": out.tokens, "error": out.error[:400]})
        return out

    # --- whole plan ---
    async def run(self, plan: Plan) -> RunReport:
        self._plan = plan
        self._integ = await create_worktree(self.repo, name=f"run-{self.run_id}", base=self.opt.base)
        self._log("run_start", {"goal": plan.goal, "tasks": len(plan.tasks), "parallel": self.opt.parallel,
                                "integration_branch": self._integ.branch,
                                "plan": [{"id": t.id, "difficulty": t.difficulty, "depends_on": t.depends_on,
                                          "description": t.description[:120]} for t in plan.tasks],
                                "tasks_full": [t.model_dump() for t in plan.tasks]})
        if self.opt.integration_test_cmd.strip():
            bad = await self._integration_check()
            if bad:  # the base is already red: every merge would be reverted, so do not start
                msg = f"integration_test_cmd does not pass even before the tasks (base red): {bad[-500:]}"
                outcomes0 = {t.id: TaskOutcome(t.id, "skipped", error=msg) for t in plan.tasks}
                for t in plan.tasks:
                    self._log("task_end", {"task_id": t.id, "status": "skipped", "attempts": 0, "escalated": False,
                                           "tokens": 0})
                report0 = RunReport(self.run_id, self._integ.branch, outcomes0)
                try:
                    await git(["worktree", "remove", "--force", str(self._integ.path)], self.repo)
                except GitError:
                    pass
                self._log("run_end", {"ok": False, "integration_branch": report0.integration_branch, "error": msg})
                return report0
        tasks = plan.by_id()
        ts = TopologicalSorter({t.id: set(t.depends_on) for t in plan.tasks})
        ts.prepare()
        sem = asyncio.Semaphore(self.opt.parallel)
        outcomes: dict[str, TaskOutcome] = {}
        running: dict[asyncio.Task[TaskOutcome], str] = {}

        async def guarded(t: PlanTask) -> TaskOutcome:
            async with sem:
                return await self._run_task(t)

        watcher = asyncio.create_task(self._watch_control(running))
        while ts.is_active():
            for tid in ts.get_ready():
                bad = [d for d in tasks[tid].depends_on if outcomes[d].status != "done"]
                if bad:
                    why = "; ".join(f"{d} ({outcomes[d].status}: {(outcomes[d].error or '-')[:80]})" for d in bad)
                    outcomes[tid] = TaskOutcome(tid, "blocked", error=f"dependency failed: {why}")
                    self._log("task_end", {"task_id": tid, "status": "blocked", "attempts": 0, "escalated": False,
                                           "tokens": 0, "error": outcomes[tid].error})
                    ts.done(tid)
                else:
                    running[asyncio.create_task(guarded(tasks[tid]))] = tid
            if not running:
                continue
            finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for fut in finished:
                tid = running.pop(fut)
                try:
                    outcomes[tid] = fut.result()
                except asyncio.CancelledError:
                    outcomes[tid] = TaskOutcome(tid, "skipped", error="cancelled by the user")
                    self._log("task_end", {"task_id": tid, "status": "skipped", "attempts": 0, "escalated": False,
                                           "tokens": 0})
                except Exception as exc:  # noqa: BLE001 - one task's error does not stop the rest of the plan
                    outcomes[tid] = TaskOutcome(tid, "failed", error=f"{type(exc).__name__}: {exc}")
                ts.done(tid)
        watcher.cancel()

        report = RunReport(self.run_id, self._integ.branch, {t.id: outcomes[t.id] for t in plan.tasks})
        try:  # remove the integration branch worktree directory; the branch itself stays for review and merge
            await git(["worktree", "remove", "--force", str(self._integ.path)], self.repo)
        except GitError:
            pass
        done = sum(1 for o in outcomes.values() if o.status == "done")
        failed = [o for o in outcomes.values() if o.status == "failed"]
        first_err = failed[0].error[:200] if failed else ""
        self._log("run_end", {"ok": report.ok, "integration_branch": report.integration_branch,
                              "done": done, "total": len(outcomes),
                              "first_error": first_err})
        if self.opt.notify:
            await asyncio.to_thread(notify, f"orchestra run {self.run_id}",
                                    f"{done}/{len(outcomes)} tasks done, branch {report.integration_branch}")
        return report


async def run_plan(plan: Plan, config: Config, repo: str | Path, store: EventStore,
                   options: RunOptions | None = None, **kw: Any) -> RunReport:
    return await Scheduler(config, repo, store, options, **kw).run(plan)
