"""rate_limited is temporary: wait with exponential backoff and retry the same worker, without counting a failure."""

from orchestra.delegate import DelegateResult
from orchestra.scheduler import RunOptions, run_plan
from test_scheduler import CFG, env, plan_of, task  # noqa: F401  (env is a fixture)


def script(statuses):
    calls = []

    async def ex(t, prompt, worker, base):
        calls.append(worker)
        return DelegateResult(status=statuses[min(len(calls), len(statuses)) - 1], error="limit")

    return ex, calls


async def test_backoff_doubles_and_does_not_count_as_failure(env):  # noqa: F811
    repo, store = env
    ex, calls = script(["rate_limited", "rate_limited", "tests_failed", "tests_failed"])
    await run_plan(plan_of(task("a")), CFG, repo, store,
                   RunOptions(max_failures=2, escalate=False, rate_limit_backoff_s=0.01), executor=ex)
    assert calls == ["cheap"] * 4
    waits = [e.payload["wait_s"] for e in store.events(kind="rate_limit_wait")]
    assert waits == [0.01, 0.02]


async def test_gives_up_after_the_retry_limit_then_escalates_once(env):  # noqa: F811
    repo, store = env
    ex, calls = script(["rate_limited"])
    rep = await run_plan(plan_of(task("a")), CFG, repo, store,
                         RunOptions(rate_limit_retries=2, rate_limit_backoff_s=0.01), executor=ex)
    assert calls == ["cheap"] * 3 + ["strong"]
    assert rep.outcomes["a"].status == "failed" and "rate_limited" in rep.outcomes["a"].error


async def test_zero_retries_keeps_plain_failure_handling(env):  # noqa: F811
    repo, store = env
    ex, calls = script(["rate_limited"])
    await run_plan(plan_of(task("a")), CFG, repo, store,
                   RunOptions(rate_limit_retries=0, max_failures=2, escalate=False), executor=ex)
    assert len(calls) == 2


def test_defaults():
    opt = RunOptions()
    assert opt.rate_limit_retries == 3 and opt.rate_limit_backoff_s == 30
