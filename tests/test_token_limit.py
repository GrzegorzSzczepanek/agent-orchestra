import sys
from pathlib import Path

from orchestra.config import AgentConfig, Config
from orchestra.delegate import delegate

SCRIPT = (
    "import json,time\n"
    "u={'inputTokens':10000,'outputTokens':100,'cacheReadTokens':9000}\n"
    "for _ in range(N):\n"
    "    print(json.dumps({'type':'event','event':{'type':'turn_end','usage':u}}), flush=True); time.sleep(0.1)\n"
)


def cfg(turns: int) -> Config:
    agent = AgentConfig(name="busy", headless=(sys.executable, "-c", SCRIPT.replace("N", str(turns)), "{task}"))
    return Config(agents={"busy": agent}, roles={"implementer": "busy"})


async def test_token_limit_kills_the_worker_mid_attempt(git_repo: Path):
    res = await delegate(cfg(200), git_repo, "x", worker="busy", timeout_s=15, token_limit=3000)
    assert res.status == "over_budget", res.error
    assert "3000" in res.error
    # 3 turns of 1100 fresh tokens each; the partial usage is reported
    assert res.usage == {"tokens_in": 30000, "tokens_out": 300, "cache_read": 27000, "cache_write": 0}


async def test_cache_reads_do_not_count_and_zero_means_no_limit(git_repo: Path):
    for limit in (5000, 0):
        res = await delegate(cfg(3), git_repo, "x", worker="busy", timeout_s=15, token_limit=limit)
        assert res.status == "ok", res.error
