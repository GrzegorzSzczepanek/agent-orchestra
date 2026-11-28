from orchestra.delegate import DelegateResult
from orchestra.scheduler import RunOptions, run_plan
from test_scheduler import CFG, env, plan_of, task  # noqa: F401  (env is a fixture)

CACHED = {"tokens_in": 100_000, "tokens_out": 100, "cache_read": 99_000}  # 1100 fresh tokens


async def test_budget_counts_tokens_without_cache_reads(env):  # noqa: F811
    repo, store = env
    calls = []

    async def ex(t, prompt, worker, base):
        calls.append(worker)
        return DelegateResult(status="tests_failed", usage=dict(CACHED))

    await run_plan(plan_of(task("a")), CFG, repo, store,
                   RunOptions(max_failures=2, escalate=False, token_budget=5000), executor=ex)
    assert len(calls) == 2  # 200k raw input would have stopped after the first attempt
    assert store.usage_for_task(next(e.payload["run_id"] for e in store.events() if e.kind == "run_start"),
                                "a")["cache_read"] == 198_000


async def test_over_budget_attempt_is_not_retried_or_escalated(env):  # noqa: F811
    repo, store = env
    calls = []

    async def ex(t, prompt, worker, base):
        calls.append(worker)
        return DelegateResult(status="over_budget", error="token limit 5000 reached")

    rep = await run_plan(plan_of(task("a")), CFG, repo, store, RunOptions(max_failures=2), executor=ex)
    assert calls == ["cheap"]
    assert rep.outcomes["a"].status == "over_budget" and "5000" in rep.outcomes["a"].error


async def test_remaining_budget_is_passed_to_the_worker(env, monkeypatch):  # noqa: F811
    repo, store = env
    seen = []

    async def fake_delegate(*a, **kw):
        seen.append(kw["token_limit"])
        return DelegateResult(status="tests_failed", usage=dict(CACHED))

    monkeypatch.setattr("orchestra.scheduler.delegate", fake_delegate)
    await run_plan(plan_of(task("a")), CFG, repo, store, RunOptions(max_failures=2, escalate=False, token_budget=5000))
    assert seen == [5000, 3900]
