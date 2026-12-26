"""Job messages use local job identity and never fall through to crew mail."""
import pytest

from shantytown import cli, ephemeral as eph, tmux
from tests.test_ephemeral import _rec, store  # noqa: F401
from tests.test_ephemeral_spawn_roles import worker, _allow  # noqa: F401


def run(root, *args):
    return cli.main(["--root", str(root), *args])


@pytest.mark.parametrize("flags", [[], ["-d"]])
def test_live_job_once_and_log_without_card(store, capsys, flags):
    root, panes, _ = store
    name = _rec(root, name="rex-123abc", state=eph.LIVE)["name"]
    panes.new_session("st-" + name)
    panes.screen = "working on tests"
    assert run(root, "inbox", *flags, name, "pause") == cli.OK
    assert "delivered" in capsys.readouterr().out
    assert panes.sent == [("st-" + name, "[from boss] pause")]
    assert run(root, "agent", "log", name) == cli.OK
    assert panes.screen in capsys.readouterr().out


def test_ended_job_uses_only_ledger_even_if_pane_remains(store, capsys):
    root, panes, _ = store
    name = _rec(root, state=eph.DONE, ended_at=60,
                result={"verdict": "failed", "summary": "build failed"},
                exit_diagnostics={"last_lines": ["timed out"]})["name"]
    panes.new_session("st-" + name)
    panes.screen = "stale"
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "ended at 1970-01-01T00:01:00Z, result on it-1" in capsys.readouterr().err
    assert run(root, "agent", "log", name) == cli.OK
    out = capsys.readouterr().out
    assert "build failed" in out and "timed out" in out and "stale" not in out
    assert not panes.sent


def test_lifecycle_refusals(store, capsys):
    root, panes, _ = store
    name = "eph-task-abcdef"
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "unknown job" in capsys.readouterr().err
    assert run(root, "agent", "log", name) == cli.REFUSED
    rec = _rec(root, name=name, state=eph.LAUNCHING)
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "launching" in capsys.readouterr().err
    eph.write(root, dict(rec, state=eph.LIVE))
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "pane not found" in capsys.readouterr().err
    assert not panes.sent


def test_queue_authority_including_kind_and_enclosing_job(worker, monkeypatch):
    name = _rec(worker.root, state=eph.LIVE)["name"]
    worker.panes.new_session("st-" + name)
    worker.panes.screen = "working"
    args = worker.root, "inbox", name, "pause"
    _allow(worker.root, 'apply = ["worker"]\n')
    assert run(*args) == cli.REFUSED
    with (worker.root / "shantytown.toml").open("a") as stream:
        stream.write('jobs = ["worker"]\n')
    assert run(*args) == cli.OK
    monkeypatch.setattr(cli, "_spawn_inside", lambda *a, **kw: name)
    assert run(*args) == cli.REFUSED
    assert worker.panes.sent == [("st-" + name, "[from wkr] pause")]


@pytest.mark.parametrize("screen", ["Do you want to proceed?", "Enter to select · ↑/↓ to navigate",
                                   "Ready to submit your answers?", "Choose\n❯ 1. Yes\n  2. No", ""])
def test_no_typing_on_unsafe_screen(store, screen):
    root, panes, _ = store
    name = _rec(root, state=eph.LIVE)["name"]
    panes.new_session("st-" + name)
    panes.screen = screen
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert not panes.sent


@pytest.mark.parametrize("body", ["a\nb", "a\rb", "\x1b", "[from another] pause"])
def test_no_multiline_controls_or_forged_sender(store, body):
    root, panes, _ = store
    name = _rec(root, state=eph.LIVE)["name"]
    panes.new_session("st-" + name)
    panes.screen = "working"
    assert run(root, "inbox", name, body) == cli.REFUSED
    assert not panes.sent


@pytest.mark.parametrize("observed", [True, False])
def test_busy_job_attempts_one_verified_submission(monkeypatch, tmp_path, observed):
    import hashlib
    from test_delivery_custody import local, keys, BUSY, BODY, OWNED, QUEUED
    panes, calls = local(monkeypatch, tmp_path, [BUSY] + [
        "Working (1s • esc to interrupt)\n" + OWNED
    ] * tmux._CODEX_LAUNCH_STABLE_POLLS + [QUEUED])
    name = "st-rex-123abc"
    if observed:
        proof = tmux.SubmissionObserved(name, hashlib.sha256(BODY.encode()).hexdigest())
        monkeypatch.setattr(panes, "_codex_native_probe", lambda *a: lambda: proof)
        assert panes.send(name, BODY, job_line=True).matches(name, BODY)
    else:
        with pytest.raises(tmux.PaneSubmissionUnverified):
            panes.send(name, BODY, job_line=True)
    assert [c[-1] for c in keys(calls)] == [BODY, "Tab"]


def test_job_parent_cannot_borrow_an_administrator_identity(store, monkeypatch):
    from shantytown import job_caller
    root, panes, _ = store
    name = _rec(root, state=eph.LIVE)["name"]
    panes.new_session("st-" + name)
    panes.screen = "working"
    monkeypatch.setattr(job_caller, "current", lambda **kw: name)
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert not panes.sent


def test_unrecognized_runtime_receives_no_keys(monkeypatch):
    from test_codex_submission import transport, keys, READY
    panes, calls = transport(monkeypatch, [READY], foreground=None)
    with pytest.raises(tmux.PaneNotAgent, match="cannot verify"):
        panes.send("st-rex-123abc", "pause", job_line=True)
    assert not keys(calls)
