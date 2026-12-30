"""Detached job viewports and the visible-only submission boundary."""
import shutil
import subprocess
import time
import uuid

import pytest

from shantytown import tmux, tmux_scope


@pytest.mark.parametrize("override,default,expected", [
    ("200x120", "80x24", (200, 120)),
    ("120x60", "80x24", (120, 60)),
    ("", "210x24", (210, 88)),
    ("", "80x140", (160, 140)),
    ("0x200", "80x24", (160, 88)),
    ("300x301", "80x24", (160, 88)),
    ("200x80 -d", "invalid", (160, 88)),
])
def test_job_dimensions(monkeypatch, override, default, expected):
    monkeypatch.setenv("SHANTY_JOB_TMUX_SIZE", override)

    def run(argv, **kw):
        assert argv == ["tmux", "-L", "private", "show-options", "-gv", "default-size"]
        return subprocess.CompletedProcess(argv, 0, stdout=default + "\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert tmux.Tmux("private")._job_size() == expected


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
@pytest.mark.parametrize("override,expected,owned", [
    ("", "160x88", True),
    ("160x100", "160x100", False),
])
def test_private_job_viewport(tmp_path, monkeypatch, override, expected, owned):
    if override:
        monkeypatch.setenv("SHANTY_JOB_TMUX_SIZE", override)
    panes = tmux.Tmux("test-" + uuid.uuid4().hex, root=tmp_path)
    monkeypatch.setattr(panes, "_bound_memory", lambda name: None)
    monkeypatch.setattr(tmux_scope, "launch_argv", lambda argv: argv)
    monkeypatch.setenv("SHELL", "/bin/sh")
    job = "st-eph-task-raptor-2"

    def run(*args):
        return subprocess.check_output(panes._cmd(*args), text=True).strip()

    def size(name):
        return run("display-message", "-p", "-t", name, "#{pane_width}x#{pane_height}")

    def display(payload, marker):
        (tmp_path / "screen").write_text(payload)
        run("send-keys", "-t", job, "cat screen", "Enter")
        for _ in range(100):
            screen = panes.capture(job, attrs=True, check=True)
            if marker in screen:
                return screen
            time.sleep(0.02)
        pytest.fail("fixture did not reach the pane")

    run("-f", "/dev/null", "new-session", "-d", "-s", "existing")
    try:
        panes.new_session("st-worker")
        panes.new_session(job, str(tmp_path))
        assert size(job) == expected
        assert panes.owns(job)
        assert run("show-options", "-wv", "-t", job, "remain-on-exit") == "on"
        with pytest.raises(RuntimeError, match="already exists"):
            panes.new_session(job)
        assert size("existing") == size("st-worker") == "80x24"
        assert run("show-options", "-gv", "default-size") == "80x24"

        lines = [str(i) for i in range(1, 81)]
        visible = display("\n".join(lines) + "\n", "79\n80")
        assert "\n".join(lines) in visible

        # The first row wraps at a space, including the two prompt cells.
        body = "start " + "a" * 151 + " continuation\n" + "more words\n" * 45
        footer = "\nGPT-6.1\n? for shortcuts\n"
        prompt = "\033[1m›\033[0m "
        # A taller override can exceed the conflict scan even when the
        # complete prompt fits. Clearing the screen isolates that limit.
        full = display(prompt + body + footer, "shortcuts")
        assert "\ncontinuation" in full
        assert tmux._codex_owned_input(full, body) is owned
        fresh = "\033[2J\033[H" + prompt + body + footer.replace("6.1", "6.2")
        visible = display(fresh, "GPT-6.2\n? for shortcuts")
        assert "\ncontinuation" in visible
        assert tmux._codex_owned_input(visible, body)

        longer = "overflow\n" * 110 + "last row"
        clipped = display(prompt + longer + footer, "last row\nGPT-6.1\n? for shortcuts")
        assert "start " in panes.capture(job, history=250)
        assert "›" not in clipped
        assert not tmux._codex_owned_input(clipped, body)
        assert not tmux._codex_owned_input(clipped, longer)
    finally:
        run("kill-server")
