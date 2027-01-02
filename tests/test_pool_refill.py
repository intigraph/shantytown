"""Advance requests belong to the normal notice queue, even for P0 room."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
import os
import time

import pytest

from shantytown import cli, config, ephemeral as eph, notice_bundle as notices
from test_stop_policy_pool import POOL, _deployment, _live, _ticket, _wait

BUNDLE = '[notice_bundle]\nagents = ["boss"]\ncount = 1\n'


def observe(root):
    notices.pool_refill(root, config.load(root))


def rows(root):
    with closing(notices.connect(root)) as db:
        return db.execute("SELECT * FROM notices ORDER BY rowid").fetchall()


def test_full_pool_crossing_delivery_and_rearm(tmp_path, monkeypatch):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    for n in (1, 2):
        _live(tmp_path, n)
    for n in (1, 2, 3):
        _ticket(tmp_path, n)
    monkeypatch.setattr(notices, "read_item", lambda *a: pytest.fail("tracker read"))
    monkeypatch.setattr(notices, "dispatch", lambda *a: pytest.fail("immediate wake"))
    observe(tmp_path)
    assert not rows(tmp_path)
    eph.drop(tmp_path, eph.tickets(tmp_path)[0]["id"], "removed", time.time())
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(observe, [tmp_path] * 4))
    row, = rows(tmp_path)
    assert row["urgent"] == 0 and row["state"] == "pending"
    assert "2/2 slots" in row["line"] and "2 locally eligible successors" in row["line"]
    _ticket(tmp_path, 2, not_before=time.time() + 600)
    observe(tmp_path)
    updated, = rows(tmp_path)
    assert updated["created"] == row["created"] and "1 locally eligible" in updated["line"]
    _ticket(tmp_path, 2)
    seen = []
    notices.on_turn(tmp_path, "boss", lambda to, body: seen.append(body) or True)
    assert len(seen) == 1 and "Refill job pool" in seen[0]
    observe(tmp_path)
    assert len(rows(tmp_path)) == 1
    _ticket(tmp_path, 4)
    observe(tmp_path)
    _ticket(tmp_path, 4, not_before=time.time() + 600)
    observe(tmp_path)
    assert [r["state"] for r in rows(tmp_path)] == ["sent", "pending"]
    _ticket(tmp_path, 4)
    observe(tmp_path)
    assert [r["state"] for r in rows(tmp_path)] == ["sent"]


def test_deficits_discount_starts_and_respect_lanes(tmp_path):
    _deployment(tmp_path, POOL.format(size=6) + "priority_slots = 1\n"
                "[ephemeral.max_agents_by_harness]\nclaude = 3\ncodex = 0\n" + BUNDLE)
    _ticket(tmp_path, 1)
    _ticket(tmp_path, 2, harness="codex")
    _ticket(tmp_path, 3, enqueued_at=time.time() - 169 * 3600)
    _ticket(tmp_path, 4, waits_on={"until": time.time() + 600})
    _ticket(tmp_path, 5, state=eph.CLAIMED, unknown=True)
    before = eph.tickets(tmp_path)
    observe(tmp_path)
    row, = rows(tmp_path)
    assert "1/6 slots" in row["line"]
    assert "1 general, 1 P0-only" in row["line"]
    assert "0 locally eligible successors, short by 3" in row["line"]
    assert eph.tickets(tmp_path) == before


def test_pending_general_start_across_reserved_and_general_releases(tmp_path, monkeypatch):
    _deployment(tmp_path, POOL.format(size=3) + "priority_slots = 1\n" + BUNDLE)
    monkeypatch.setattr(notices, "dispatch", lambda *a: pytest.fail("immediate wake"))
    _live(tmp_path, 1, priority=0)
    _live(tmp_path, 2, priority=2)
    _ticket(tmp_path, 1, priority=2, state=eph.CLAIMED,
            claimed_at=time.time(), claimed_by=os.getpid())
    claim, = eph.tickets(tmp_path)
    holders = {job["priority"]: job for job in eph.live(tmp_path)}

    observe(tmp_path)
    original, = rows(tmp_path)
    assert "3/3 slots" in original["line"] and "0 general, 0 P0-only" in original["line"]

    for priority, used, general in [(0, 2, 0), (2, 1, 1)]:
        eph.write(tmp_path, dict(holders[priority], state=eph.DONE))
        observe(tmp_path)
        pending, = rows(tmp_path)
        assert pending["id"] == original["id"] and pending["state"] == "pending"
        assert f"{used}/3 slots" in pending["line"]
        assert f"{general} general, 1 P0-only" in pending["line"]
        assert "0 locally eligible successors, short by 3" in pending["line"]
        assert eph.tickets(tmp_path) == [claim]

    delivered = []
    notices.on_turn(tmp_path, "boss", lambda to, body: delivered.append(body) or True)
    assert len(delivered) == 1 and pending["line"] in delivered[0]

    # Filling both openings still leaves the buffer one short.
    _ticket(tmp_path, 2, priority=0)
    for n in (3, 4, 5):
        _ticket(tmp_path, n, priority=2)
    observe(tmp_path)
    assert [r["state"] for r in rows(tmp_path)] == ["sent"]
    _ticket(tmp_path, 6, priority=2)
    observe(tmp_path)
    _ticket(tmp_path, 2, priority=0, not_before=time.time() + 600)
    observe(tmp_path)
    sent, fresh = rows(tmp_path)
    assert sent["state"] == "sent" and fresh["state"] == "pending"
    assert "2/3 slots" in fresh["line"] and "0 general, 1 P0-only" in fresh["line"]
    assert "3 locally eligible successors, short by 0" in fresh["line"]


def test_p0_uses_reserve_first(tmp_path):
    _deployment(tmp_path, POOL.format(size=3) + "priority_slots = 1\n" + BUNDLE)
    _ticket(tmp_path, 1, priority=0)
    _ticket(tmp_path, 2, account_wait=_wait("codex"), harness="codex")
    observe(tmp_path)
    row, = rows(tmp_path)
    assert "2 general, 0 P0-only" in row["line"]


@pytest.mark.parametrize("settings", [BUNDLE, POOL.format(size=2), POOL.format(size=0) + BUNDLE])
def test_disabled(tmp_path, settings):
    _deployment(tmp_path, settings)
    observe(tmp_path)
    assert not notices.database(tmp_path).exists()


def test_holds_unknown_and_busy_database(tmp_path, capsys):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    path = eph.pool_path(tmp_path)
    path.parent.mkdir(exist_ok=True)
    for value in ('{"paused":true}', '{"draining":true}', '{'):
        path.write_text(value)
        observe(tmp_path)
        assert not notices.database(tmp_path).exists()
    assert "UNKNOWN" in capsys.readouterr().err
    path.unlink()
    with closing(notices.connect(tmp_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        observe(tmp_path)
        assert "UNKNOWN" in capsys.readouterr().err
    assert not rows(tmp_path)
    observe(tmp_path)
    assert len(rows(tmp_path)) == 1


def test_only_real_successful_drain_queues_notice(tmp_path, monkeypatch):
    from shantytown import job_caller, queue_wake
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    cfg, error = config.load_or_default(tmp_path)
    assert not error
    args = SimpleNamespace(root=tmp_path, dry_run=True, slot_released=True)
    monkeypatch.setattr(job_caller, "drain_refusal", lambda root: "")
    monkeypatch.setattr(queue_wake, "start_if_held", lambda root: None)
    assert cli._spawn_drain(args, cfg.ephemeral) == cli.OK
    assert not notices.database(tmp_path).exists()
    args.dry_run = False
    with monkeypatch.context() as held:
        held.setattr(cli, "_host_verdict", lambda cfg: SimpleNamespace(refusal="held"))
        assert cli._spawn_drain(args, cfg.ephemeral) == cli.OK
        assert not notices.database(tmp_path).exists()
    assert cli._spawn_drain(args, cfg.ephemeral) == cli.OK
    assert len(rows(tmp_path)) == 1


def test_overlapping_drains_recheck_changed_snapshot(tmp_path, monkeypatch):
    from shantytown import stop_pool

    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    for n in (1, 2):
        _live(tmp_path, n)
    for n in (1, 2, 3):
        _ticket(tmp_path, n)

    snapshot = stop_pool.refill_line
    readings = []

    def overlap(root, cfg, now):
        line = snapshot(root, cfg, now)
        readings.append(line.line)
        if len(readings) == 1:
            eph.drop(root, eph.tickets(root)[0]["id"], "removed", now)
            # Both drains must return before the older observation can commit.
            observe(root)
            observe(root)
        return line

    monkeypatch.setattr(stop_pool, "refill_line", overlap)
    observe(tmp_path)
    row, = rows(tmp_path)
    assert readings == ["", row["line"]]
    assert "2 locally eligible successors" in row["line"]


def test_failed_refill_only_retries_while_latched(tmp_path):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    for n in (1, 2):
        _live(tmp_path, n)
        _ticket(tmp_path, n)
    observe(tmp_path)
    assert notices.on_turn(tmp_path, "boss", lambda *_: False) is False
    original, = rows(tmp_path)
    assert original["state"] == "pending"

    def recover_then_fail(*_):
        _ticket(tmp_path, 3)
        observe(tmp_path)
        return False

    assert notices.on_turn(tmp_path, "boss", recover_then_fail) is False
    _ticket(tmp_path, 3, not_before=time.time() + 600)
    observe(tmp_path)
    fresh, = rows(tmp_path)
    assert fresh["state"] == "pending" and fresh["id"] != original["id"]


def test_sent_warning_escalates_once_per_level(tmp_path):
    _deployment(tmp_path, POOL.format(size=7) + BUNDLE)
    for n in range(9):
        _ticket(tmp_path, n)
    seen = []

    def deliver_once(expected):
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(observe, [tmp_path] * 4))
        before = len(seen)
        notices.on_turn(tmp_path, "boss", lambda _, body: seen.append(body) or True)
        assert len(seen) == before + 1
        assert expected in seen[-1]
        observe(tmp_path)
        assert [r["state"] for r in rows(tmp_path)] == ["sent"] * len(seen)

    deliver_once("7/7 slots")
    for n in range(3):
        _ticket(tmp_path, n, not_before=time.time() + 600)
    deliver_once("6/7 slots")
    for n in range(3, 9):
        _ticket(tmp_path, n, not_before=time.time() + 600)
    deliver_once("0/7 slots")
    _ticket(tmp_path, 1)
    observe(tmp_path)
    _ticket(tmp_path, 1, not_before=time.time() + 600)
    observe(tmp_path)
    assert len(rows(tmp_path)) == 3


def test_pending_escalation_tracks_current_need_and_preserves_unknown(tmp_path):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    for n in (1, 2):
        _ticket(tmp_path, n)
    observe(tmp_path)

    def worsen_during_send(*_):
        _ticket(tmp_path, 1, not_before=time.time() + 600)
        observe(tmp_path)
        return None

    notices.on_turn(tmp_path, "boss", worsen_during_send)
    unknown, pending = rows(tmp_path)
    assert unknown["state"] == "UNKNOWN" and unknown["batch"]
    assert pending["state"] == "pending" and pending["urgent"] == 0
    _ticket(tmp_path, 2, not_before=time.time() + 600)
    observe(tmp_path)
    original, updated = rows(tmp_path)
    assert dict(original) == dict(unknown)
    assert updated["id"] == pending["id"] and updated["created"] == pending["created"]
    assert "0/2 slots" in updated["line"]

    for n in (1, 2):
        _ticket(tmp_path, n)
    observe(tmp_path)
    observe(tmp_path)
    assert [dict(r) for r in rows(tmp_path)] == [dict(unknown)]
    _ticket(tmp_path, 1, not_before=time.time() + 600)
    observe(tmp_path)
    assert [r["state"] for r in rows(tmp_path)] == ["UNKNOWN", "pending"]


def test_legacy_sent_warning_escalates_for_priority_room_only(tmp_path):
    _deployment(tmp_path, POOL.format(size=2) + "priority_slots = 1\n" + BUNDLE)
    _live(tmp_path, 1, priority=2)
    with closing(notices.connect(tmp_path)) as db, db:
        db.execute("DROP TABLE refill")
        db.execute("CREATE TABLE refill (recipient TEXT PRIMARY KEY, notice TEXT)")
        db.execute("INSERT INTO refill VALUES ('boss', 'old')")
        db.execute("""INSERT INTO notices (id,recipient,kind,line,state)
                      VALUES ('old','boss','refill','arbitrary legacy text','sent')""")
    observe(tmp_path)
    assert notices.on_turn(tmp_path, "boss", lambda *_: True)
    observe(tmp_path)
    old, new = rows(tmp_path)
    assert old["line"] == "arbitrary legacy text"
    assert "0 general, 1 P0-only" in new["line"]
    assert new["state"] == "sent" and new["urgent"] == 0


def test_interrupted_refill_retains_receipt_and_allows_escalation(tmp_path):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    for n in (1, 2):
        _ticket(tmp_path, n)
    observe(tmp_path)

    def crash(*_):
        raise SystemExit

    with pytest.raises(SystemExit):
        notices.on_turn(tmp_path, "boss", crash)
    original, = rows(tmp_path)
    assert original["state"] == "UNKNOWN"
    observe(tmp_path)
    notices.on_turn(tmp_path, "boss", lambda *_: pytest.fail("replayed interrupted warning"))
    _ticket(tmp_path, 1, not_before=time.time() + 600)
    observe(tmp_path)
    retained, escalation = rows(tmp_path)
    assert dict(retained) == dict(original)
    assert escalation["state"] == "pending" and "1/2 slots" in escalation["line"]
    _ticket(tmp_path, 1)
    observe(tmp_path)
    assert [dict(row) for row in rows(tmp_path)] == [dict(original)]


@pytest.mark.parametrize("recede_before_receipt", [False, True])
def test_failed_low_during_escalation_still_needs_delivery(tmp_path, recede_before_receipt):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    for n in (1, 2):
        _ticket(tmp_path, n)
    observe(tmp_path)

    def worsen_during_send(*_):
        _ticket(tmp_path, 1, not_before=time.time() + 600)
        observe(tmp_path)
        if recede_before_receipt:
            _ticket(tmp_path, 1)
            observe(tmp_path)
        return False

    assert notices.on_turn(tmp_path, "boss", worsen_during_send) is False
    _ticket(tmp_path, 1)
    observe(tmp_path)
    warning, = rows(tmp_path)
    assert warning["state"] == "pending" and "2/2 slots" in warning["line"]
    assert notices.on_turn(tmp_path, "boss", lambda *_: True)
    observe(tmp_path)
    assert [r["state"] for r in rows(tmp_path)] == ["sent"]


@pytest.mark.parametrize("low_sent", [False, True])
def test_idle_pool_wakes_admin_once_after_low_buffer(tmp_path, low_sent):
    _deployment(tmp_path, POOL.format(size=2) + BUNDLE)
    policy = config.load(tmp_path).notice_bundle
    wakes = []

    def sweep():
        notices.sweep(tmp_path, policy, (None, None, lambda to, body: wakes.append((to, body)) or True))

    for n in (1, 2):
        _ticket(tmp_path, n)
    observe(tmp_path)
    low, = rows(tmp_path)
    assert "2/2 slots" in low["line"]
    if low_sent:
        sweep()
        assert len(wakes) == 1
        wakes.clear()

    for n in (1, 2):
        _ticket(tmp_path, n, not_before=time.time() + 600)
    observe(tmp_path)
    notices.sweep(tmp_path, policy, (None, None, lambda *_: False))
    pending, = [row for row in rows(tmp_path) if row["state"] == "pending"]
    assert "0/2 slots" in pending["line"]
    assert (low["id"] == pending["id"]) == (not low_sent)

    for _ in range(3):
        observe(tmp_path)
        sweep()
    (recipient, body), = wakes
    assert recipient == "boss"
    assert "Refill job pool: 0/2 slots" in body and "2 general" in body

    for n in range(5):
        _ticket(tmp_path, n)
    observe(tmp_path)
    for n in range(5):
        _ticket(tmp_path, n, not_before=time.time() + 600)
    observe(tmp_path)
    sweep()
    assert len(wakes) == 2


TRIAGE = '[roles.planner]\n[triage]\nrecipient_role = "planner"\n'
BOTH = BUNDLE.replace('"boss"', '"boss", "intake"')


def planner_pool(root, *, bundle=BOTH, extra=""):
    _deployment(root, POOL.format(size=2) + extra + TRIAGE + bundle)
    (root / "crew/intake.json").write_text(
        '{"role":"lead","roles":["planner"],"reports_to":"boss"}')


def test_planner_coalesces_retries_and_rearms_independently(tmp_path, monkeypatch):
    planner_pool(tmp_path)
    monkeypatch.setattr(notices, "read_item", lambda *a: pytest.fail("tracker read"))
    monkeypatch.setattr(notices, "dispatch", lambda *a: pytest.fail("immediate wake"))
    observe(tmp_path)
    admin, planner = rows(tmp_path)
    assert [admin["recipient"], planner["recipient"]] == ["boss", "intake"]
    assert not planner["urgent"] and "Seeds hauls" in planner["line"]
    assert "submit" in planner["line"] and "rank" in planner["line"]
    assert notices.on_turn(tmp_path, "boss", lambda *_: True)
    assert notices.on_turn(tmp_path, "intake", lambda *_: False) is False
    for n in range(1, 5):
        _ticket(tmp_path, n)
        observe(tmp_path)
    sent, pending = rows(tmp_path)
    assert sent["state"] == "sent" and pending["state"] == "pending"
    assert pending["id"] == planner["id"] and "short by 1" in pending["line"]
    assert notices.on_turn(tmp_path, "intake", lambda *_: True)
    observe(tmp_path)
    assert len(rows(tmp_path)) == 2
    _ticket(tmp_path, 5)
    observe(tmp_path)
    _ticket(tmp_path, 5, not_before=time.time() + 600)
    observe(tmp_path)
    assert [r["state"] for r in rows(tmp_path)] == ["sent", "sent", "pending", "pending"]


@pytest.mark.parametrize("case", ["unknown", "same", "disabled", "remote", "retired", "stopped"])
def test_unavailable_planner_keeps_admin(tmp_path, case):
    planner_pool(tmp_path, bundle=BUNDLE if case == "disabled" else BOTH)
    card = tmp_path / "crew/intake.json"
    if case in ("unknown", "same"):
        card.unlink()
        if case == "same":
            (tmp_path / "crew/boss.json").write_text('{"role":"administrator","roles":["planner"]}')
    elif case == "remote":
        card.write_text('{"role":"planner","host":"elsewhere"}')
    elif case == "retired":
        card.write_text('{"role":"planner","retired":true}')
    elif case == "stopped":
        (tmp_path / "stopped").mkdir()
        (tmp_path / "stopped/intake.json").write_text('{"at":1}')
    observe(tmp_path)
    admin, = rows(tmp_path)
    assert admin["recipient"] == "boss"


def test_reserved_opening_alone_does_not_request_more_general_work(tmp_path):
    planner_pool(tmp_path, extra="priority_slots = 1\n")
    for n in range(1, 4):
        _ticket(tmp_path, n, priority=2)
    observe(tmp_path)
    admin, planner = rows(tmp_path)
    assert "1 P0-only" in planner["line"] and "short by 1" in planner["line"]
    _ticket(tmp_path, 4, priority=2)
    observe(tmp_path)
    remaining, = rows(tmp_path)
    assert remaining["id"] == admin["id"] and "short by 0" in remaining["line"]


def test_down_planner_does_not_duplicate_admin_wake(tmp_path):
    from shantytown.files import FilesRegistry

    planner_pool(tmp_path)
    observe(tmp_path)
    sent = []
    routes = (FilesRegistry(tmp_path / "crew").get, lambda card: card.name == "boss",
              lambda to, body: sent.append(to) or True)
    notices.sweep(tmp_path, config.load(tmp_path).notice_bundle, routes)
    assert sent == ["boss"]
    assert [r["state"] for r in rows(tmp_path)] == ["sent", "pending"]
    assert notices.on_turn(tmp_path, "intake", lambda *_: True)
