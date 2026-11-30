"""Agent binaries installed under another nvm Node version must still be found (claude under v22, default Node v26)."""

import os
import shutil
from pathlib import Path

from orchestra.clients import main as client_main
from orchestra.node_env import ensure_node

ROOT = Path(__file__).resolve().parent.parent


def _exe(path: Path, body: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


def _env(monkeypatch, tmp_path: Path, versions: dict[str, list[str]], on_path: list[str]) -> Path:
    for version, names in versions.items():
        bin_dir = tmp_path / "nvm" / "versions" / "node" / version / "bin"
        _exe(bin_dir / "node", f"echo {version}")
        for name in names:
            _exe(bin_dir / name)
    plain = tmp_path / "plain"
    _exe(plain / "node", "echo v26.0.0")
    for name in on_path:
        _exe(plain / name)
    monkeypatch.setenv("NVM_DIR", str(tmp_path / "nvm"))
    monkeypatch.setenv("PATH", str(plain))
    return plain


def test_claude_from_newest_nvm_version_is_appended(monkeypatch, tmp_path):
    plain = _env(monkeypatch, tmp_path, {"v20.1.0": ["claude"], "v22.2.0": ["claude"], "v23.0.0": []}, ["cmd"])
    ensure_node()
    assert "v22.2.0" in shutil.which("claude")
    assert shutil.which("node") == str(plain / "node")  # appended: the default Node still wins
    before = os.environ["PATH"]
    ensure_node()
    assert os.environ["PATH"] == before  # idempotent


def test_path_untouched_when_claude_already_available(monkeypatch, tmp_path):
    plain = _env(monkeypatch, tmp_path, {"v22.2.0": ["claude"]}, ["cmd", "claude"])
    ensure_node()
    assert os.environ["PATH"] == str(plain)


def test_detect_finds_claude_under_nvm(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path, {"v22.2.0": ["claude"]}, ["cmd", "vibe"])
    assert client_main(["--detect", "--config", str(ROOT / "agents.toml"), "--skill", "unused"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "claude"


def test_detect_says_why_another_client_was_chosen(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path, {}, ["cmd", "vibe"])
    assert client_main(["--detect", "--config", str(ROOT / "agents.toml"), "--skill", "unused"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "vibe"  # stdout stays machine readable
    assert "claude not found" in out.err and "vibe" in out.err
