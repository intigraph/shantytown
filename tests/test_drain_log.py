"""A queued launch's stderr survives the detached drain, bounded and private."""
import contextlib
import io
import os
import subprocess
import sys
import time

import pytest

from shantytown import cli, drain_log
from shantytown import ephemeral as eph
from test_ephemeral import _st, store  # noqa: F401
from test_host_admission import TASK

KEY = "PRIVATE KEY-----"


def _segments(root):
    return [drain_log.path(root), drain_log.path(root).with_name(drain_log.OLD)]


def _drain(root, *lines):
    with contextlib.redirect_stderr(io.StringIO()) as shown, drain_log.keep(root):
        for line in lines:
            print(line, file=sys.stderr)
    return shown.getvalue(), drain_log.path(root).read_text()


@pytest.fixture
def queued(store, monkeypatch):  # noqa: F811
    root, panes, launched = store
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda r, **k: True)
    notices = []
    monkeypatch.setattr(cli, "_spawn_queue_notice",
                        lambda a, t, message, **k: notices.append(message))
    req = eph.Request(job="task", item="it-1", repo="o/n", harness="claude")
    eph.enqueue(root, eph.ticket_for(req, harness="claude", priority=1,
                                     requester="boss", now=eph.time.time()))
    return root, panes, notices


# --- the notice names the log ---------------------------------------------------------

@pytest.mark.parametrize("rc,cause", [(cli.OK, "launch failed"), (cli.REFUSED, "launch refused")])
def test_a_failed_queued_launch_names_the_log_that_holds_its_lines(queued, rc, cause):
    root, panes, _ = queued
    said = "first-run TRUST prompt in st-x — REFUSED: fixture reason. Nothing pressed."
    panes.behaviour.update(rc=rc, delivered=False,
                           during=lambda a: print("  " + said, file=sys.stderr))
    _st(root, "--drain")
    rec, = eph.records(root)
    log = drain_log.path(root)
    assert rec["result"]["cause"] == cause
    assert f"; launcher log: {log}\n" in rec["result"]["summary"] + "\n"
    text = log.read_text()
    assert said in text and f"{rec['name']}: {cause}" in text
    # The notice points at the log. It does not repeat what the launcher printed.
    assert "TRUST prompt" not in eph.report_text(rec)


def test_a_dropped_ticket_names_the_log(queued, monkeypatch):
    root, _panes, notices = queued
    (ticket,) = eph.tickets(root)
    eph.enqueue(root, dict(ticket, recoveries=1))     # it crashed once already
    real = cli._cmd_spawn

    def crash(a, **k):
        if getattr(a, "_ticket", None):
            raise RuntimeError("fixture crash")
        return real(a, **k)
    monkeypatch.setattr(cli, "_cmd_spawn", crash)
    _st(root, "--drain")
    dropped, = eph.dropped(root, time.time())
    assert "launch crashed: RuntimeError: fixture crash" in dropped["reason"]
    assert f"; launcher log: {drain_log.path(root)}" in dropped["reason"]
    assert "startup failed. Kept at " in notices[0]
    assert "fixture crash" not in notices[0] and "launcher log" not in notices[0]
    assert "fixture crash" in drain_log.path(root).read_text()


def test_a_direct_launch_names_no_log(queued):
    root, panes, _ = queued
    for ticket in eph.tickets(root):
        eph.drop(root, ticket["id"], "fixture", 0)
    panes.behaviour.update(rc=cli.REFUSED, delivered=False)
    _st(root, *TASK, "it-2")
    rec, = eph.records(root)
    assert rec["result"]["cause"] == "launch refused"
    assert "launcher log" not in rec["result"]["summary"]
    assert not drain_log.path(root).exists()


def test_an_unwritable_log_is_reported_and_never_stops_the_drain(queued, tmp_path):
    root, panes, _ = queued
    outside = tmp_path / "outside"
    outside.write_text("keep")
    eph.ledger_dir(root).mkdir(exist_ok=True)
    drain_log.path(root).symlink_to(outside)
    panes.behaviour.update(rc=cli.OK, delivered=False)
    _st(root, "--drain")
    rec, = eph.records(root)
    assert rec["result"]["cause"] == "launch failed"
    assert "launcher log not written (OSError)" in rec["result"]["summary"]
    assert str(drain_log.path(root)) not in rec["result"]["summary"]
    assert outside.read_text() == "keep"


def test_a_dry_run_writes_no_log(queued):
    root, _panes, _ = queued
    assert _st(root, "--drain", "-n") == cli.OK
    assert not drain_log.path(root).exists()


def test_an_unreadable_config_is_logged(queued):
    root, _panes, _ = queued
    (root / "shantytown.toml").write_text("not toml [")
    assert _st(root, "--drain") == cli.REFUSED
    assert "refused:" in drain_log.path(root).read_text()


# --- rotation and permissions ---------------------------------------------------------

def test_the_log_rotates_and_stays_bounded(tmp_path):
    for n in range(100):
        drain_log.append(tmp_path, f"line {n:03}\n".encode(), limit=64)
    new, old = _segments(tmp_path)
    assert all(0 < p.stat().st_size <= 64 for p in (new, old))
    assert new.read_text().endswith("line 099\n")
    kept = (old.read_text() + new.read_text()).split("\n")[:-1]
    assert kept == [f"line {n:03}" for n in range(100 - len(kept), 100)]
    assert sorted(p.name for p in eph.ledger_dir(tmp_path).glob("queue-drain*")) == [
        drain_log.NAME, drain_log.OLD]


def test_an_oversized_log_keeps_only_its_tail(tmp_path):
    drain_log.append(tmp_path, b"x" * 100 + b"END\n", limit=1000)
    drain_log.append(tmp_path, b"new\n", limit=16)
    new, old = _segments(tmp_path)
    assert old.read_bytes() == b"x" * 12 + b"END\n" and new.read_bytes() == b"new\n"


def test_concurrent_drains_share_one_bound(tmp_path):
    code = ("import sys; from shantytown import drain_log\n"
            "for _ in range(40): drain_log.append(sys.argv[1], b'y' * 99 + b'\\n', limit=1000)")
    jobs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)]) for _ in range(3)]
    assert [p.wait(timeout=60) for p in jobs] == [0, 0, 0]
    for segment in _segments(tmp_path):
        lines = segment.read_text().splitlines()
        assert segment.stat().st_size <= 1000 and set(lines) == {"y" * 99}


def test_both_segments_are_owner_only_whatever_the_umask(tmp_path):
    before = os.umask(0)
    try:
        for _ in range(3):
            drain_log.append(tmp_path, b"z" * 40, limit=64)
    finally:
        os.umask(before)
    assert [p.stat().st_mode & 0o777 for p in _segments(tmp_path)] == [0o600, 0o600]
    assert eph.ledger_dir(tmp_path).stat().st_mode & 0o777 == 0o700


def test_a_log_others_could_read_is_closed_to_them(tmp_path):
    eph.ledger_dir(tmp_path).mkdir()
    log = drain_log.path(tmp_path)
    log.write_text("before\n")
    log.chmod(0o644)
    drain_log.append(tmp_path, b"after\n")
    assert log.stat().st_mode & 0o777 == 0o600 and log.read_text() == "before\nafter\n"


@pytest.mark.parametrize("name", [drain_log.NAME, drain_log.OLD])
@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_a_planted_link_is_refused_and_its_target_kept(tmp_path, name, kind):
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    eph.ledger_dir(tmp_path).mkdir()
    if name == drain_log.OLD:
        drain_log.append(tmp_path, b"full", limit=4)
    target = eph.ledger_dir(tmp_path) / name
    target.symlink_to(outside) if kind == "symlink" else os.link(outside, target)
    with pytest.raises((OSError, ValueError)):
        drain_log.append(tmp_path, b"new", limit=4)
    assert outside.read_bytes() == b"keep" and target.read_bytes() == b"keep"


# --- redaction and non-disclosure -----------------------------------------------------

@pytest.mark.parametrize("secret,line", [
    ("ghp_" + "a1" * 15, "push failed for {}"),
    ("sk-ant-" + "b2" * 15, "key {} refused"),
    ("fixture-bearer", "Authorization: Bearer {}"),
    ("fixture-pass", "password={} rejected"),
    ("user:fixture-word", "clone https://{}@example.invalid/r failed"),
])
def test_credentials_are_masked_in_the_log(tmp_path, secret, line):
    shown, text = _drain(tmp_path, line.format(secret), "next line")
    assert secret in shown                      # the terminal is unchanged
    assert secret not in text and "[REDACTED]" in text and "next line" in text


def test_a_token_is_masked_before_the_line_is_cut(tmp_path):
    token = "ghp_" + "c3" * 20
    _shown, text = _drain(tmp_path, "x" * (drain_log.LINE_MAX - 10) + " " + token)
    assert "ghp_" not in text and len(text) < drain_log.LINE_MAX + 100


def test_a_private_key_block_is_left_out(tmp_path):
    _shown, text = _drain(tmp_path, "before", "-----BEGIN " + KEY, "Zml4dHVyZQ", "a2V5",
                          "-----END " + KEY + " after", "last")
    assert "Zml4dHVyZQ" not in text and "a2V5" not in text
    assert all(word in text for word in ("before", "[REDACTED KEY]", "after", "last"))


def test_a_stray_key_header_does_not_silence_the_log(tmp_path):
    _shown, text = _drain(tmp_path, "-----BEGIN " + KEY,
                          *["body"] * drain_log.KEY_LINES, "still logged")
    assert "body" not in text and "still logged" in text


def test_child_output_and_stdout_are_not_logged(tmp_path, capfd):
    with drain_log.keep(tmp_path):
        subprocess.run([sys.executable, "-c",
                        "import sys; print('child words', file=sys.stderr)"], check=True)
        print("stdout words")
        print("launcher words", file=sys.stderr)
    text = drain_log.path(tmp_path).read_text()
    assert "launcher words" in text
    assert "child words" not in text and "stdout words" not in text


def test_a_crash_is_logged_and_stderr_is_restored(tmp_path):
    before = sys.stderr
    with pytest.raises(RuntimeError), drain_log.keep(tmp_path):
        print("unfinished", end="", file=sys.stderr)
        raise RuntimeError("fixture end")
    text = drain_log.path(tmp_path).read_text()
    assert "unfinished\n" in text and "drain ended: RuntimeError: fixture end" in text
    assert sys.stderr is before and drain_log.failure("eph-x", "launch failed") == ""
