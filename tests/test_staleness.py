import os
from pathlib import Path

from orchestra.staleness import RUNNING, CodeVersion


def package(tmp_path: Path) -> Path:
    pkg = tmp_path / "src" / "orchestra"
    (pkg / "testing").mkdir(parents=True)
    (pkg / "a.py").write_text("x = 1\n")
    (pkg / "testing" / "b.py").write_text("y = 1\n")
    (tmp_path / "agents.toml").write_text("[agents]\n")
    return pkg


def test_unchanged_code_gives_no_message(tmp_path: Path):
    pkg = package(tmp_path)
    version = CodeVersion(pkg)
    os.utime(pkg / "a.py", (1, 1))  # a checkout may touch files without changing them
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "a.pyc").write_bytes(b"1")
    assert version.stale_message() == ""


def test_changed_added_removed_or_config_change_is_reported(tmp_path: Path):
    pkg = package(tmp_path)
    for change in (lambda: (pkg / "testing" / "b.py").write_text("y = 2\n"),
                   lambda: (pkg / "c.py").write_text("z = 1\n"),
                   lambda: (pkg / "c.py").unlink(),
                   lambda: (tmp_path / "agents.toml").write_text("[agents.new]\n")):
        version = CodeVersion(pkg)
        change()
        assert "restart" in version.stale_message().lower()


def test_running_instance_matches_the_installed_code():
    assert RUNNING.stale_message() == ""
