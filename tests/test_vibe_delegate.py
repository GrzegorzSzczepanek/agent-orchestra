import json
import sys
from pathlib import Path

from orchestra.config import AgentConfig, Config, load_config
from orchestra.delegate import delegate

# a stand-in for vibe: streams one assistant message and writes export.json into --output-dir
SCRIPT = """
import json, pathlib, sys
out = pathlib.Path(sys.argv[sys.argv.index('--output-dir') + 1])
out.mkdir(parents=True, exist_ok=True)
(out / 'export.json').write_text(json.dumps({'cost_usd': 0.5, 'usage': {'input_tokens': 100, 'output_tokens': 7, 'cached_input_tokens': 60}}))
pathlib.Path('where.txt').write_text(str(out))
print(json.dumps({'type': 'message', 'role': 'assistant', 'generationStatus': 'completed', 'content': [{'type': 'text', 'text': 'all done'}]}))
"""


def test_headless_argv_export_dir():
    cfg = load_config("agents.toml")
    for name in ("vibe", "vibe-low"):
        agent = cfg.agents[name]
        assert agent.streams_output
        argv = agent.headless_argv("t", export_dir="/tmp/e")
        assert argv[argv.index("--output") + 1] == "streaming"
        assert argv[argv.index("--output-dir") + 1] == "/tmp/e"
        bare = agent.headless_argv("t")
        assert "--output-dir" not in bare and "{export_dir}" not in bare


async def test_usage_comes_from_the_export_and_the_dir_is_removed(git_repo: Path):
    agent = AgentConfig(name="v", headless=(sys.executable, "-c", SCRIPT, "--output-dir", "{export_dir}", "{task}"))
    res = await delegate(Config(agents={"v": agent}, roles={"implementer": "v"}), git_repo, "x", worker="v")
    assert res.status == "ok", res.error
    assert res.usage == {"tokens_in": 100, "tokens_out": 7, "cache_read": 60, "cache_write": 0}
    assert res.cost_usd == 0.5 and res.worker_text == "all done"
    export_dir = Path((Path(res.worktree) / "where.txt").read_text())
    assert not export_dir.exists()
    assert Path(res.worktree) not in export_dir.parents  # never part of the diff
