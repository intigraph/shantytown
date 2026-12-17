"""A pane still in a logind session scope is not yet bounded: wait or refuse.

`systemctl --user set-property` reaches only units of the user's own manager.
Reading a fresh pane while it is still in its tmux server's session-N.scope
returned that scope, set-property failed with "Unit not found", and the launch
was refused although the pane moved into its own scope moments later.
"""
from __future__ import annotations

import os

from shantytown import panemem

UID = os.getuid()
SESSION = "/user.slice/user-%d.slice/session-7.scope" % UID
OWN = ("/user.slice/user-%d.slice/user@%d.service/app.slice/"
       "tmux-spawn-fixture.scope" % (UID, UID))


def _sequence(monkeypatch, paths):
    reads = iter(paths)
    current = {}

    def scope_of_pid(pid):
        current["path"] = next(reads, paths[-1])
        return current["path"].rsplit("/", 1)[1]

    monkeypatch.setattr(panemem, "scope_of_pid", scope_of_pid)
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: current["path"])
    checked = []

    def exclusive(pid, path):
        checked.append(path)
        return True, "ok"

    monkeypatch.setattr(panemem, "scope_is_exclusive_to", exclusive)
    return checked


def test_session_scope_is_waited_past_until_the_pane_has_its_own(monkeypatch):
    checked = _sequence(monkeypatch, [SESSION, SESSION, OWN])
    scope, why = panemem.resolve_pane_scope(
        123, timeout_s=1.0, poll_s=0, launcher="launcher.scope")
    assert (scope, why) == ("tmux-spawn-fixture.scope", "ok")
    assert checked == [OWN]


def test_session_scope_that_never_moves_is_refused_not_bounded(monkeypatch):
    checked = _sequence(monkeypatch, [SESSION])
    scope, why = panemem.resolve_pane_scope(
        123, timeout_s=0.0, poll_s=0, launcher="launcher.scope")
    assert scope is None
    assert "not under this user's systemd manager" in why
    assert checked == []


def test_user_manager_ownership_reads_path_components():
    assert panemem._under_user_manager(OWN, UID)
    assert not panemem._under_user_manager(SESSION, UID)
    assert not panemem._under_user_manager(OWN, UID + 1)
