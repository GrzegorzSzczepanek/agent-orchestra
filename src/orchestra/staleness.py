"""Detect when the running orchestra code no longer matches the code on disk."""

from __future__ import annotations

import hashlib
from pathlib import Path


def _digest(package_dir: Path) -> str:
    """Hash the contents and relative paths of all *.py files plus agents.toml, if present."""
    entries: list[tuple[str, bytes]] = []
    for path in sorted(package_dir.rglob("*.py")):
        try:
            entries.append((str(path.relative_to(package_dir)), path.read_bytes()))
        except OSError:
            continue
    config = package_dir.parents[1] / "agents.toml"
    if config.exists():
        try:
            entries.append(("../agents.toml", config.read_bytes()))
        except OSError:
            pass
    hasher = hashlib.sha256()
    for name, data in entries:
        hasher.update(name.encode())
        hasher.update(b"\0")
        hasher.update(data)
    return hasher.hexdigest()


class CodeVersion:
    def __init__(self, package_dir: Path = Path(__file__).parent):
        self._package_dir = package_dir
        self._digest = _digest(package_dir)

    def stale_message(self) -> str:
        if _digest(self._package_dir) == self._digest:
            return ""
        return "The orchestra code changed since this process started; restart it to run the current code."


RUNNING = CodeVersion()
