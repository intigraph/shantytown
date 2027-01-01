"""A failed MCP containment preparation is CANNOT_TELL, never a crash.

aegis-5x2x c10: `st agent spawn --ephemeral` died with "NameError: name
'subprocess' is not defined". The except clause around mcp_limits.prepare_launch
names subprocess.SubprocessError, and Python evaluates that name only when the
body raises, so the happy path never noticed the missing import. The crash
happened after the pane existed, leaving a LAUNCHING job at a bare shell."""
from types import SimpleNamespace
import subprocess

import pytest

from shantytown import cli, job_launch, mcp_limits
from shantytown.protocols import Agent


def _admit(monkeypatch):
    monkeypatch.setattr(cli, "_administrator_launch", lambda *a: False)
    monkeypatch.setattr(cli.quiet_time_mod, "read", lambda *a: SimpleNamespace(held=False))
    monkeypatch.setattr(job_launch, "for_card", lambda *a: None)
    monkeypatch.setattr(cli, "_window_launch_gate", lambda *a: None)
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda *a, **kw: "")
    monkeypatch.setattr(cli.harness_mod, "require_role_harness", lambda *a, **kw: None)
    monkeypatch.setattr(cli.harness_mod, "name_for", lambda *a, **kw: "claude")
    monkeypatch.setattr(cli, "_session_for", lambda *a: "fixture-session")


@pytest.mark.parametrize("error", [
    RuntimeError("parent not ready"), OSError("gone"),
    subprocess.CalledProcessError(1, ["systemctl", "--user", "show"],
        stderr="Failed to connect to user scope bus via local transport: Argument list too long"),
])
def test_failed_preparation_is_reported_not_raised(tmp_path, monkeypatch, capsys, error):
    def fail(*_a, **_kw):
        raise error
    _admit(monkeypatch)
    monkeypatch.setattr(mcp_limits, "prepare_launch", fail)
    started = []
    runtime = SimpleNamespace(compose=lambda *a: "fixture command never executed",
                              start=lambda *a: started.append(a))
    panes = SimpleNamespace(new_session=lambda *a, **kw: None, respawn=lambda *a, **kw: pytest.fail("replaced the pane"))
    card = Agent("worker-1", role="worker", harness="claude")
    args = SimpleNamespace(root=tmp_path)
    assert cli._launch_admitted(args, card, panes, runtime) == cli.CANNOT_TELL
    # A background queue drain discards stderr; the spawner needs the cause
    # on its namespace to retain it in the job result (aegis-za4f.12).
    assert "MCP containment preparation failed" in args._startup_failure
    assert (error.stderr if isinstance(error, subprocess.CalledProcessError)
            else str(error)) in args._startup_failure
    assert started == []
    assert not args._pane_scope_unsettled     # only the scope refusal is retried
    assert "MCP containment preparation failed" in capsys.readouterr().err


@pytest.mark.parametrize("settles", [True, False])
def test_an_unsettled_scope_gets_one_fresh_pane(tmp_path, monkeypatch, settles):
    class Started(Exception):
        pass

    _admit(monkeypatch)
    scopes = iter([(None, "still in session-7.scope"),
                   ("tmux-spawn-1.scope", "ok") if settles else (None, "still in session-7.scope")])
    monkeypatch.setattr(mcp_limits, "enabled", lambda *a: True)
    monkeypatch.setattr(mcp_limits.panemem, "resolve_pane_scope", lambda pid, **kw: next(scopes))
    prepared, calls = [], []
    monkeypatch.setattr(mcp_limits, "prepare", lambda root, agent, pid: prepared.append(pid))
    pids = iter(["11", "22"])

    def start(*_a):
        raise Started

    runtime = SimpleNamespace(compose=lambda *a: "fixture command never executed", start=start)
    panes = SimpleNamespace(new_session=lambda *a, **kw: calls.append("new"),
                            respawn=lambda *a, **kw: calls.append("respawn"),
                            pane_pid=lambda session: next(pids))
    card = Agent("worker-1", role="worker", harness="claude")
    args = SimpleNamespace(root=tmp_path)
    if settles:
        with pytest.raises(Started):          # reached the harness start
            cli._launch_admitted(args, card, panes, runtime)
        assert prepared == [22]               # bounded the fresh pane, never the first
    else:
        assert cli._launch_admitted(args, card, panes, runtime) == cli.CANNOT_TELL
        assert args._pane_scope_unsettled and prepared == []
        assert "session-7.scope" in args._startup_failure
    assert calls == ["new", "respawn"]
