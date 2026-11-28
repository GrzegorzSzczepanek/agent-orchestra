import sys
import time

import pytest

from orchestra.worktree import IdleTimeout, run


async def test_silent_process_is_killed_by_idle_timeout(tmp_path):
    t0 = time.monotonic()
    with pytest.raises(IdleTimeout):
        await run([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, timeout=60, idle_timeout=1.5)
    assert time.monotonic() - t0 < 10


async def test_chatty_process_survives_idle_timeout(tmp_path):
    code = "import time\nfor i in range(4):\n    print(i, flush=True); time.sleep(0.7)"
    rc, out, _ = await run([sys.executable, "-c", code], tmp_path, timeout=60, idle_timeout=1.5)
    assert rc == 0 and out.split() == ["0", "1", "2", "3"]


async def test_hard_timeout_still_applies(tmp_path):
    with pytest.raises(TimeoutError):
        await run([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, timeout=1)
