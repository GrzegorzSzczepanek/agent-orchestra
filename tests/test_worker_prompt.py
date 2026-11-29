from orchestra.plan import PlanTask
from orchestra.scheduler import build_prompt


def test_worker_is_told_not_to_run_the_whole_suite():
    task = PlanTask(id="a", description="d", acceptance=["ok"], test_cmd="pytest -q tests/test_a.py")
    prompt = build_prompt(task)
    assert "pytest -q tests/test_a.py" in prompt
    assert "Do not run the full test suite" in prompt
    assert "Do not run the full test suite" in build_prompt(task, feedback="x", previous_diff="y", escalated=True)
