from orchestra.scheduler import RunOptions, run_plan
from test_scheduler import CFG, env, good, make_exec, plan_of, src_test, task  # noqa: F401  (env is a fixture)


async def test_every_task_with_attempts_is_recorded(env):  # noqa: F811
    repo, store = env
    ex = make_exec(repo, lambda tid, w, n: good(tid) if tid == "ok" else {f"test_{tid}.py": src_test(tid)})
    plan = plan_of(task("ok"), task("bad"), task("child", ["bad"]))
    rep = await run_plan(plan, CFG, repo, store, RunOptions(max_failures=1, escalate=False), executor=ex)
    rows = {r["task_id"]: r for r in store.delegations()}
    assert set(rows) == {"ok", "bad"}  # the blocked task never reached a worker
    assert rows["ok"]["outcome"] == "pending" and rows["bad"]["outcome"] == "rejected"
    assert rows["ok"]["run_id"] == rep.run_id
    assert rows["ok"]["diff_tokens"] > 0 and rows["ok"]["worker_tokens_in"] == 100
    assert rows["bad"]["diff_tokens"] == 0
