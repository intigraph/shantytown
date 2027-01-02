"""Helpers that `st` starts with -I find the application, and nothing else does.

The interpreter here is a bare virtual environment, like the protected job
controller's private one: it can import the package from nowhere by itself.
"""
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
from types import SimpleNamespace
import venv

import pytest

from shantytown import codex, ephemeral, isolated_helper, job_commit, offload, runtime

ROOT = Path(__file__).parents[1]


@pytest.fixture(scope="module")
def bare(tmp_path_factory):
    host = tmp_path_factory.mktemp("bare") / "host"
    venv.create(host, with_pip=False)
    python = str(host / "bin/python")
    probe = subprocess.run([python, "-I", "-c", "import shantytown"], capture_output=True, text=True)
    assert "No module named 'shantytown'" in probe.stderr
    return python


@pytest.fixture
def foreign(tmp_path, monkeypatch):
    """An unrelated directory whose own `shantytown` says so when it is loaded."""
    decoy = tmp_path / "unrelated/shantytown"
    decoy.mkdir(parents=True)
    (decoy / "__init__.py").write_text("raise SystemExit('ambient package')\n")
    monkeypatch.setenv("PYTHONPATH", str(decoy.parent))
    return decoy.parent


def test_main_check_starts_from_a_foreign_directory(bare, foreign, monkeypatch):
    monkeypatch.setattr(sys, "executable", bare)
    answer = subprocess.run(shlex.split(ephemeral.main_check_command()), cwd=foreign,
                            capture_output=True, text=True, timeout=30)
    # Not a repository: the real helper says UNKNOWN and never "contained".
    assert answer.returncode == 2 and "verdict=UNKNOWN" in answer.stdout, answer.stderr


def test_worker_patch_hook_starts_from_a_foreign_directory(bare, foreign, monkeypatch):
    monkeypatch.setattr(runtime, "_hook_interpreter", lambda: bare)
    [command] = [hook["command"]
                 for group in codex.settings_for_role("worker")["hooks"]["PreToolUse"]
                 for hook in group["hooks"] if "codex_pre_edit" in hook["command"]]

    def run(payload):
        return subprocess.run(command, shell=True, input=payload, cwd=foreign,
                              capture_output=True, text=True, timeout=30)

    assert (run("{}").returncode, run("{}").stderr) == (0, "")
    # Malformed input fails inside the application, not before it is found.
    broken = run("{")
    assert broken.returncode and str(ROOT / "shantytown/codex_pre_edit.py") in broken.stderr


def test_commit_hook_starts_in_a_checkout_with_its_own_package(bare, foreign, tmp_path, monkeypatch):
    policy = tmp_path / ".shanty"
    policy.mkdir()
    (policy / "shantytown.toml").write_text(
        "[publication]\nitem_prefix = \"example-\"\n[publication.denylist]\n"
        "internal-host = '\\b[a-z0-9.-]+\\.example\\.test\\b'\n")
    monkeypatch.setenv("SHANTY_ROOT", str(policy))
    monkeypatch.setattr(sys, "executable", bare)
    job = tmp_path / "job"

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=test@example.org",
                               "-C", str(foreign), *args], capture_output=True, text=True, timeout=60)

    assert git("init", "-q").returncode == 0
    assert git("add", "-A").returncode == 0
    assert git("commit", "-qm", "base").returncode == 0
    assert git("worktree", "add", "-qb", "repair", str(job)).returncode == 0
    assert job_commit.install(job, public=True) == "installed"
    assert job_commit.install(job, public=True) == "installed"  # the same bytes again
    refused = git("-C", str(job), "commit", "--allow-empty", "-m", "node.example.test")
    assert refused.returncode and "internal-host" in refused.stderr
    admitted = git("-C", str(job), "commit", "--allow-empty", "-m", "fix: repair")
    assert admitted.returncode == 0, admitted.stderr


@pytest.mark.linux_only("systemd pane scopes")
def test_offload_watcher_reports_ready_from_a_foreign_directory(bare, foreign, tmp_path, monkeypatch):
    signal = tmp_path / "signal"
    signal.write_text(json.dumps(dict(signed_in=False, gaming=False, heavy_video=False)))
    started = []
    monkeypatch.setattr(sys, "executable", bare)
    monkeypatch.setattr(offload.os, "setpriority", lambda *_: None)
    monkeypatch.setattr(offload.os, "getpriority", lambda *_: 10)
    monkeypatch.setattr(offload, "control", lambda *_: None)
    monkeypatch.setattr(offload.panemem, "resolve_pane_scope", lambda _: ("tmux-spawn-42.scope", "ok"))
    offload.prepare(signal, SimpleNamespace(pane_pid=lambda _: "42"), "session",
                    run=lambda argv, **_: started.append(argv))
    [argv] = started
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "systemctl").write_text("#!/bin/sh\nexit 0\n")
    (tools / "systemctl").chmod(0o755)
    monkeypatch.chdir(tmp_path)  # a socket address has a short limit
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind("notify")
        listener.settimeout(20)
        watcher = subprocess.Popen(
            argv[argv.index(bare):], cwd=foreign, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "PATH": str(tools), "NOTIFY_SOCKET": os.path.relpath("notify", foreign)})
        try:
            assert listener.recv(64) == b"READY=1\nWATCHDOG=1"
        finally:
            watcher.kill()
            watcher.wait(timeout=5)


def test_an_installed_package_keeps_the_plain_command(bare, monkeypatch):
    """A changed commit hook reads as a foreign one on a host that has the old bytes."""
    monkeypatch.setattr(isolated_helper, "_installed", lambda python: python == bare)
    assert isolated_helper.command("shantytown.offload", bare) == [bare, "-I", "-m", "shantytown.offload"]
    other = isolated_helper.command("shantytown.offload", "/absent/python")
    assert other[:3] == ["/absent/python", "-I", "-c"]
    assert other[4:] == [str(ROOT), "shantytown.offload"]


def test_an_interpreter_that_cannot_answer_is_not_called_installed(bare):
    assert not isolated_helper._installed("/absent/python")
    assert not isolated_helper._installed(bare)


def test_no_caller_builds_its_own_isolated_module_command():
    spelled = re.compile(r"""-I['", ]+-m\b""")
    assert spelled.search('"-I", "-m"') and spelled.search("python -I -m x")
    found = [path.name for path in (ROOT / "shantytown").glob("*.py")
             if path.name != "isolated_helper.py" and spelled.search(path.read_text())]
    assert found == []
