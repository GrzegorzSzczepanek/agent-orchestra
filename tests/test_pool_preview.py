import sys

from orchestra.config import AgentConfig, Config, describe_pool


def cfg(*names: str) -> Config:
    agents = {n: AgentConfig(name=n, headless=(sys.executable, "{task}")) for n in (*names, "boss")}
    return Config(agents=agents, roles={"implementer": names[0], "planner": "boss"})


def test_one_worker_takes_easy_and_medium():
    assert describe_pool(["a"], "boss") == "easy: a | medium: a | hard: boss"


def test_two_workers_split_by_difficulty():
    assert describe_pool(["a", "b"], "boss") == "easy: a | medium: b | hard: boss"


def test_extra_workers_are_named_as_idle():
    assert describe_pool(["claude", "commandcode", "vibe", "x"], "boss") == (
        "easy: claude | medium: commandcode | hard: boss | no tasks: vibe, x")


def test_empty_pool_falls_back_to_the_implementer():
    assert describe_pool([], "boss", implementer="a") == "easy: a | medium: a | hard: boss"


def test_matches_what_the_scheduler_does():
    c = cfg("a", "b", "c")
    c.worker_pool = ("a", "b", "c")
    text = describe_pool(c.workers(), "boss")
    for difficulty in ("easy", "medium", "hard"):
        assert f"{difficulty}: {c.worker_for_difficulty(difficulty)}" in text
