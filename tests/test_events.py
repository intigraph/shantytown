"""The stop-event stream — persist(survival) + drain(delivery) + BLOCK-ONCE.
shantytown #6 (arnold's ruling gt-wisp-w4j2af).

The two rails under test: (1) survival — an event persists even when the
destination is down, and drains when the destination next stops; (2) BLOCK-ONCE —
a destination with one pending event drains it ONCE, then a later drain is empty
so it can idle. A drain that re-returns delivered events wedges the tier.
"""
from __future__ import annotations

import json
import sys

import pytest

from shantytown.events import ALREADY_DELIVERED, FilesEvents, NullEvents, StopEvent


@pytest.fixture(params=["files", "null"])
def store(request, tmp_path):
    """Both implementations, same tests — the two-impl rule as a fixture. If one
    behaves differently, the store leaked its backend into its semantics."""
    return FilesEvents(tmp_path / "events") if request.param == "files" else NullEvents()


# --- survival: persisted before read, does not need the destination live --------

def test_persist_survives_a_down_destination(store):
    ev = store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    assert ev.to == "maldoon" and ev.frm == "ellie"
    # maldoon never had to be "up" — the event is already recorded and drainable.
    drained = store.drain("maldoon")
    assert [e.frm for e in drained] == ["ellie"]


def test_a_rise_carries_its_reason(store):
    store.persist(to="hammond", frm="ellie", reason="lead-unreachable", rose=True)
    got = store.drain("hammond")
    assert len(got) == 1
    assert got[0].rose is True and got[0].reason == "lead-unreachable"


# --- BLOCK-ONCE: the rail that keeps a lead from wedging -------------------------

def test_drain_returns_each_event_ONCE_then_idles(store):
    """A destination with one pending event drains it once; the NEXT drain is
    empty — so a later stop lets it idle instead of re-blocking forever."""
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    first = store.drain("maldoon")
    assert len(first) == 1, "first drain must deliver the event"
    second = store.drain("maldoon")
    assert second == [], "BLOCK-ONCE violated: a delivered event drained again -> wedge"


def test_a_new_event_after_a_drain_is_delivered(store):
    """Block-once marks the delivered ones, not the stream — a fresh event still
    drains. (Otherwise the lead would go deaf after its first event.)"""
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    store.drain("maldoon")                       # delivers #1
    store.persist(to="maldoon", frm="tim", reason=None, rose=False)   # #2 arrives
    got = store.drain("maldoon")
    assert [e.frm for e in got] == ["tim"], "a new event after a drain must deliver"


# --- addressing: I only drain what is addressed to ME ---------------------------

def test_drain_is_scoped_to_the_recipient(store):
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    store.persist(to="hammond", frm="grant", reason=None, rose=False)
    assert [e.frm for e in store.drain("maldoon")] == ["ellie"]
    assert [e.frm for e in store.drain("hammond")] == ["grant"]


# --- accept: DEFERRAL, not filtering (aegis-w9z1) --------------------------------

def test_a_rejected_event_stays_pending_and_delivers_later(store):
    """The reader declines to be woken by a turn boundary. If `accept` DROPPED the
    event instead of holding it, a stop would be lost every time its sender
    happened to still be mid-flight — a silent hole exactly where the tier is
    supposed to be durable."""
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    assert store.drain("maldoon", lambda e: False) == [], "rejected -> not delivered"
    assert [e.frm for e in store.drain("maldoon")] == ["ellie"], \
        "a rejected event was consumed, not deferred — the stop is gone"


def test_accept_is_per_event(store):
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    store.persist(to="maldoon", frm="tim", reason=None, rose=False)
    got = store.drain("maldoon", lambda e: e.frm == "tim")
    assert [e.frm for e in got] == ["tim"]
    assert [e.frm for e in store.drain("maldoon")] == ["ellie"]


# --- the fields that make an event actionable ------------------------------------

def test_persist_stamps_a_time_and_records_the_item(store):
    ev = store.persist(to="maldoon", frm="ellie", reason=None, rose=False,
                       item="it-7", item_status="in_progress")
    assert ev.ts > 0, "no timestamp -> events cannot be ordered, aged, or trusted"
    got = store.drain("maldoon")[0]
    assert (got.item, got.item_status, got.ts) == ("it-7", "in_progress", ev.ts)


def test_drain_returns_events_oldest_first(store):
    """ev-10 sorts BEFORE ev-2 as a string, and the reader now picks the LATEST
    event per agent — so a lexicographic order would hand it the wrong one."""
    for i in range(11):
        store.persist(to="maldoon", frm=f"a{i}", reason=None, rose=False)
    got = store.drain("maldoon")
    assert [e.frm for e in got] == [f"a{i}" for i in range(11)]


def test_empty_drain_is_not_an_error(store):
    """A destination with nothing pending drains [] — the idle case, the common
    case, and NOT a failure."""
    assert store.drain("nobody-home") == []


# --- corruption must not dam the store (the ev-172 incident, 2026-07-23) ---------

def test_one_corrupt_file_does_not_dam_the_store(tmp_path, capsys):
    """An EMPTY event file (writer killed mid-write, pre-atomic persist) made
    pending() raise for EVERY destination: 47 events sat undeliverable behind one
    0-byte file, the coordinator's Stop hook died on every stop, and a closed
    security bead was re-slung twice from the resulting stale picture (aegis-jk40).
    The store must deliver everything it CAN read, and say what it skipped."""
    store = FilesEvents(tmp_path / "events")
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    (tmp_path / "events" / "ev-172.json").write_text("")          # the specimen
    store.persist(to="maldoon", frm="tim", reason=None, rose=False)
    got = store.drain("maldoon")
    assert [e.frm for e in got] == ["ellie", "tim"], \
        "readable events on both sides of the corrupt file must still deliver"
    assert "ev-172" in capsys.readouterr().err, \
        "the skip must be LOUD — silent tolerance hides the corruption forever"


def test_persist_is_atomic_no_tmp_left_behind(tmp_path):
    """persist() goes through tmp+rename now; the tmp must not survive, or the
    glob would try to read it (it matches nothing today, but a leaked partial
    file is exactly the class that caused this incident)."""
    store = FilesEvents(tmp_path / "events")
    store.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    left = list((tmp_path / "events").glob("*.tmp"))
    assert left == [], f"tmp files leaked: {left}"


# --- aegis-jms5s8: the rise's CAUSE must survive persistence ------------------
# route_stop computes WHICH of four unreachable causes fired (restart a lead with
# no pane / RELAUNCH one that cannot drain / UNVERIFIED when the process could not
# be read) and carries it as Routing.detail. persist() used to drop it, so every
# rise reached the coordinator as an anonymous "lead-unreachable". Measured
# 2026-09-06: five rises in one evening, detail=None on all five, and the cause
# had to be guessed across six rounds because the channel discarded it.

def test_persisted_event_carries_the_cause_detail(tmp_path):
    """NOT the guard — it reads the RETURNED object, so it passes even with the
    original bug (which dropped detail only on the way to disk). Verified by
    mutation: removing the JSON write leaves this test green and fails the two
    below. Kept as a constructor check, marked so nobody mistakes it for cover."""
    ev = FilesEvents(tmp_path / "events").persist(
        to="sattler", frm="malcolm", reason="lead-unreachable", rose=True,
        detail="wu is UP but CANNOT DRAIN: carries no `stop_event` hook")
    assert "CANNOT DRAIN" in (ev.detail or "")


def test_the_cause_survives_a_write_and_read_back(tmp_path):
    """The write is the easy half. It is the READ that the coordinator does."""
    store = FilesEvents(tmp_path / "events")
    store.persist(to="sattler", frm="malcolm", reason="lead-unreachable", rose=True,
                  detail="wu is DOWN (no pane 'shanty-wu') — restart it")
    back = store.pending("sattler")
    assert len(back) == 1
    assert back[0].detail == "wu is DOWN (no pane 'shanty-wu') — restart it"


def test_two_rises_with_the_same_reason_stay_distinguishable(tmp_path):
    """The whole point. Same `reason`, OPPOSITE remedies — restart vs relaunch.
    Collapsing them is what trained the coordinator to read the channel as noise."""
    store = FilesEvents(tmp_path / "events")
    store.persist(to="sattler", frm="a", reason="lead-unreachable", rose=True,
                  detail="wu is DOWN (no pane) — restart it")
    store.persist(to="sattler", frm="b", reason="lead-unreachable", rose=True,
                  detail="wu is UP but CANNOT DRAIN — RELAUNCH it")
    details = sorted((e.detail or "") for e in store.pending("sattler"))
    assert len(set(details)) == 2, "two causes collapsed into one indistinguishable string"


def test_an_event_written_before_jms5s8_reads_as_no_detail(tmp_path):
    """Absent key is NOT an empty string and NOT a fabricated cause: an old event
    genuinely carried none, so None is the correct reading rather than a default."""
    root = tmp_path / "events"
    root.mkdir(parents=True)
    (root / "ev-1.json").write_text(json.dumps({
        "to": "sattler", "frm": "malcolm", "reason": "lead-unreachable",
        "rose": True, "delivered": False, "ts": 1.0}))
    assert FilesEvents(root).pending("sattler")[0].detail is None


def test_stop_claim_racing_live_delivery_rechecks_the_receipt(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    producer = FilesEvents(tmp_path)
    consumer = FilesEvents(tmp_path)
    event = producer.persist("lead", "job", "ephemeral-result", False, key="job")
    preparing = Event()
    sending = Event()

    def send():
        sending.set()
        assert preparing.wait(timeout=5)
        return True

    def accept(candidate):
        preparing.set()
        return candidate == event

    with ThreadPoolExecutor(max_workers=1) as pool:
        live = pool.submit(producer.deliver_once, event, send)
        assert sending.wait(timeout=5)
        assert consumer.drain("lead", accept) == []
        assert live.result(timeout=5) is True
    assert producer.deliver_once(event, lambda: pytest.fail("duplicate wake")) is ALREADY_DELIVERED


def test_stop_drain_winning_before_live_send_prevents_a_duplicate(tmp_path):
    events = FilesEvents(tmp_path)
    event = events.persist("lead", "job", "ephemeral-result", False, key="job")
    assert FilesEvents(tmp_path).drain("lead") == [event]
    assert events.deliver_once(event, lambda: pytest.fail("duplicate wake")) is ALREADY_DELIVERED


def test_stalled_send_does_not_block_stop_batch(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    events = FilesEvents(tmp_path)
    stuck = events.persist("lead", "job", "ephemeral-result", False)
    other = events.persist("lead", "other", "stop", False)
    sending, release = Event(), Event()
    consumer = FilesEvents(tmp_path)
    marked = []
    write = consumer._write_json

    def record(path, data):
        marked.append(path.stem)
        write(path, data)

    monkeypatch.setattr(consumer, "_write_json", record)

    def send():
        sending.set()
        return release.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        live = pool.submit(events.deliver_once, stuck, send)
        try:
            assert sending.wait(timeout=2)
            batch = pool.submit(consumer.drain, "lead")
            assert batch.result(timeout=2) == [stuck, other]
            assert marked == [other.id, stuck.id]
            assert not events.pending("lead")
        finally:
            release.set()
        assert live.result(timeout=2)
    assert not events.drain("lead")


@pytest.mark.parametrize("damage,error", [
    ("missing", "FileNotFoundError"),
    ("truncated", "JSONDecodeError"),
    ("busy", "FileNotFoundError"),
])
def test_damaged_neighbor_during_claim(tmp_path, capsys, monkeypatch, damage, error):
    import fcntl

    store = FilesEvents(tmp_path)
    healthy = store.persist("lead", "first", "ephemeral-result", False)
    broken = store.persist("lead", "second", "ephemeral-result", False)
    path = tmp_path / f"{broken.id}.json"
    flock = fcntl.flock

    def contend(stream, flags):
        if stream.name == str(path):
            path.unlink()
            raise BlockingIOError
        return flock(stream, flags)

    def accept(event):
        if event == broken:
            if damage == "busy":
                monkeypatch.setattr(fcntl, "flock", contend)
            elif damage == "missing":
                path.unlink()
            else:
                path.write_text('{"private":')
        return True

    assert store.drain("lead", accept) == [healthy]
    warning = capsys.readouterr().err
    assert path.name in warning and error in warning and "private" not in warning
    assert store.drain("lead") == []
    if damage == "truncated":
        assert path.read_text() == '{"private":'
    else:
        assert not path.exists()


@pytest.mark.parametrize("contents", [
    None, "[]", '{"to":"lead","frm":"job","ts":"private"}',
    '{"to":"lead","frm":"job","delivered":"private"}',
])
def test_invalid_receipt_is_not_proof(tmp_path, capsys, contents):
    store = FilesEvents(tmp_path)
    event = store.persist("lead", "job", None, False)
    path = tmp_path / f"{event.id}.json"
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents)
        assert store.pending("lead") == []
        warning = capsys.readouterr().err
        assert path.name in warning and "private" not in warning
    assert store.deliver_once(event, lambda: pytest.fail("invalid receipt")) is False
    assert path.name in capsys.readouterr().err


def test_close_error_after_receipt_preserves_claim(tmp_path, monkeypatch, capsys):
    store = FilesEvents(tmp_path)
    event = store.persist("lead", "first", "ephemeral-result", False)
    lock = store._lock

    def lock_with_failed_close(stream, wait, deadline):
        close = stream.close

        def failed_close():
            close()
            raise OSError("private")

        monkeypatch.setattr(stream, "close", failed_close)
        return lock(stream, wait, deadline)

    monkeypatch.setattr(store, "_lock", lock_with_failed_close)
    assert store.drain("lead") == [event]
    assert "OSError" in capsys.readouterr().err
    assert store.drain("lead") == []


@pytest.mark.parametrize("failure", ["render", "render-broken-stderr", "missing-broken-stderr"])
def test_partial_claim_render_failure_keeps_healthy_result(tmp_path, capsys, monkeypatch, failure):
    from shantytown import stop_event

    store = FilesEvents(tmp_path)
    store.persist("lead", "first", "ephemeral-result", False, item="one", detail="DONE")
    other = store.persist("lead", "second", "ephemeral-result", False, item="two")
    compose = stop_event._compose_reason

    def render(batch, *args, **kwargs):
        if len(batch) == 1:
            raise ValueError("private")
        store.drain("lead", lambda event: event == other)
        return compose(batch, *args, **kwargs)

    claim = store._claim

    def remove_before_claim(event, **options):
        if event == other:
            (tmp_path / f"{other.id}.json").unlink()
        return claim(event, **options)

    if failure == "missing-broken-stderr":
        monkeypatch.setattr(store, "_claim", remove_before_claim)
    else:
        monkeypatch.setattr(stop_event, "_compose_reason", render)

    def broken_pipe(text):
        raise BrokenPipeError

    with monkeypatch.context() as patch:
        if failure != "render":
            patch.setattr(sys.stderr, "write", broken_pipe)
        stop_event._drain(store, "lead")
        stop_event._drain(store, "lead")
    captured = capsys.readouterr()
    reason = json.loads(captured.out)["reason"]
    assert "one" in reason and "DONE" in reason and "two" not in reason
    if failure == "render":
        assert "ValueError" in captured.err and "private" not in captured.err
    assert store.drain("lead") == []


def test_failed_claim_write_leaves_only_that_event_pending(tmp_path, monkeypatch, capsys):
    store = FilesEvents(tmp_path)
    first = store.persist("lead", "first", None, False)
    second = store.persist("lead", "second", None, False)
    write = store._write_json

    def fail_second(path, data):
        if path.stem == second.id:
            raise OSError("private")
        write(path, data)

    monkeypatch.setattr(store, "_write_json", fail_second)
    assert store.drain("lead") == [first]
    warning = capsys.readouterr().err
    assert f"{second.id}.json" in warning and "OSError" in warning and "private" not in warning
    assert FilesEvents(tmp_path).drain("lead") == [second]
