"""Best effort desktop notification that never breaks a run.

Text is always passed as process arguments, never interpolated into a script.
"""

import os
import shutil
import subprocess
import sys


def notify(title: str, body: str) -> bool:
    """Show a desktop notification if possible and return whether it ran."""
    if os.environ.get("ORCHESTRA_NOTIFY") == "0":
        return False

    if sys.platform == "darwin":
        tool = shutil.which("osascript")
        if tool is None:
            return False
        argv = [
            tool,
            "-e",
            "on run argv",
            "-e",
            "display notification (item 1 of argv) with title (item 2 of argv)",
            "-e",
            "end run",
            body,
            title,
        ]
    else:
        tool = shutil.which("notify-send")
        if tool is None:
            return False
        argv = [tool, "--", title, body]

    try:
        subprocess.run(argv, timeout=10, capture_output=True, check=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return True
