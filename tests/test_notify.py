"""Desktop notification when a run ends. Never breaks a run, never interpolates text into a script."""

from orchestra import notify as n


def test_macos_passes_text_as_arguments(monkeypatch):
    calls = []
    monkeypatch.delenv("ORCHESTRA_NOTIFY", raising=False)
    monkeypatch.setattr(n.sys, "platform", "darwin")
    monkeypatch.setattr(n.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(n.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)))
    evil = 'x" & do shell script "boom'
    assert n.notify("Title", evil) is True
    argv, kw = calls[0]
    assert argv[0].endswith("osascript") and argv[-2:] == [evil, "Title"]
    assert all(evil not in part for part in argv[:-2]) and kw.get("timeout")


def test_linux_uses_notify_send(monkeypatch):
    calls = []
    monkeypatch.delenv("ORCHESTRA_NOTIFY", raising=False)
    monkeypatch.setattr(n.sys, "platform", "linux")
    monkeypatch.setattr(n.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(n.subprocess, "run", lambda argv, **kw: calls.append(argv))
    assert n.notify("T", "-m") is True
    assert calls[0][1:] == ["--", "T", "-m"]


def test_disabled_missing_tool_and_errors_return_false(monkeypatch):
    monkeypatch.setattr(n.sys, "platform", "darwin")
    monkeypatch.setattr(n.shutil, "which", lambda name: "/usr/bin/osascript")

    def boom(*a, **kw):
        raise OSError("no")

    monkeypatch.setattr(n.subprocess, "run", boom)
    monkeypatch.delenv("ORCHESTRA_NOTIFY", raising=False)
    assert n.notify("t", "b") is False
    monkeypatch.setattr(n.shutil, "which", lambda name: None)
    assert n.notify("t", "b") is False
    monkeypatch.setenv("ORCHESTRA_NOTIFY", "0")
    monkeypatch.setattr(n.shutil, "which", lambda name: "/usr/bin/osascript")
    monkeypatch.setattr(n.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not run")))
    assert n.notify("t", "b") is False
