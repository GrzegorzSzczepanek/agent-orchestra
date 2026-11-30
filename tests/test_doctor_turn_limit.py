"""A smoke request that stops at the turn limit proves login, credits and rate limit are fine."""

from orchestra.doctor import PASS, WARN, run_doctor
from orchestra.config import load_config
from test_doctor import ROOT, _with_extra_passthrough, by_name, fake_path  # noqa: F401  (fake_path is a fixture)


async def test_max_turns_smoke_keeps_health_green(fake_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_CMD_HEADLESS_CODE", "8")
    rep = await run_doctor(_with_extra_passthrough("FAKE_CMD_HEADLESS_CODE"), smoke=True, timeout=20, others=False)
    checks = by_name(rep)
    assert checks["cmd: smoke test headless"].status == WARN
    assert checks["commandcode health"].status == PASS
    assert "turn limit" in checks["commandcode health"].detail
    assert rep.ok
