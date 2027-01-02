"""A bead blocked on a HUMAN is stopped, not waiting — and nothing re-asked.

The specimen: a P1 SECURITY bead (two live outward-facing bot tokens in git
history) sat BLOCKED for seventeen days. Surfaced to a human once, then blocked,
and blocked meant invisible — off `bd ready`, off the Rule Zero sweep, off every
capacity report. The only thing still touching it was the plate reader, handing
it to an agent to fail on; removing THAT (the right fix) removed the last thing
that looked at it at all.
"""
from __future__ import annotations
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from shantytown.inbox import is_blocked
from shantytown.notify import (BLOCKED_MIN_AGE_DAYS, BlockedStaleAlerter,
                               BlockedMisstatusAlerter, _bead_age_days,
                               _blocked_kind)

NOW = datetime(2026, 8, 2, tzinfo=timezone.utc).timestamp()


def _row(bid, days_old, *, labels=("decision-needed",), status="blocked",
         prio=1, assignee="muldoon", updated_days=0):
    created = datetime.fromtimestamp(NOW - days_old * 86400, timezone.utc)
    updated = datetime.fromtimestamp(NOW - updated_days * 86400, timezone.utc)
    return {"id": bid, "status": status, "labels": list(labels), "priority": prio,
            "assignee": assignee, "title": f"{bid} title",
            "created_at": created.isoformat().replace("+00:00", "Z"),
            "updated_at": updated.isoformat().replace("+00:00", "Z")}


class _Push:
    def __init__(self, ok=True):
        self.msgs = []; self.ok = ok
    def __call__(self, reg, panes, msg):
        self.msgs.append(msg); return "sattler" if self.ok else None


def _alerter(tmp_path, rows, push, now=NOW, details=None):
    details = details or {row["id"]: _detail() for row in rows}
    return BlockedStaleAlerter(tmp_path, reg=None, panes=None, push=push,
                                 bd_blocked=lambda: rows,
                                 bd_show=lambda bid: details[bid], now=now)


def _detail(*deps):
    return {"dependencies": [
        {"id": bid, "dependency_type": "blocks", "status": status}
        for bid, status in deps
    ]}


def _misstatus(tmp_path, rows, details, push):
    return BlockedMisstatusAlerter(
        tmp_path, reg=None, panes=None, push=push,
        bd_blocked=lambda: rows, bd_show=lambda bid: details[bid], now=NOW)


def test_all_closed_dependencies_are_reported_as_MIS_STATUS_not_age(tmp_path):
    push = _Push()
    rows = [_row("hac0", 18)]
    got = _misstatus(tmp_path, rows, {
        "hac0": _detail(("9p7a1", "closed"), ("b7ve", "closed"))}, push).sweep()
    assert got == ["hac0"]
    assert "MIS-STATUSED" in push.msgs[0] and "EVERY one is closed" in push.msgs[0]
    assert "Clear/correct the status" in push.msgs[0]


def test_a_genuinely_open_blocker_is_NOT_misstatused(tmp_path):
    push = _Push()
    rows = [_row("real", 40)]
    got = _misstatus(tmp_path, rows, {
        "real": _detail(("done", "closed"), ("still-open", "open"))}, push).sweep()
    assert got == [] and push.msgs == []


def test_a_blocked_bead_with_NO_dependencies_is_NOT_misstatused(tmp_path):
    push = _Push()
    rows = [_row("prose-block", 40)]
    got = _misstatus(tmp_path, rows, {"prose-block": _detail()}, push).sweep()
    assert got == [] and push.msgs == []


# --- the clock. This is the part that would silently defeat the whole feature --

def test_age_comes_from_created_NOT_updated(tmp_path):
    """updated_at is reset by ANY touch — a comment, a label, a rehome. The
    17-day bead read ZERO days on updated_at because a roster cut touched it
    that morning. A re-surfacer built on updated_at is silenced by its own
    fleet's housekeeping, which is how the bead stayed quiet."""
    r = _row("degd", days_old=17, updated_days=0)
    assert round(_bead_age_days(r, NOW)) == 17, "age followed updated_at — the silencing bug"


def test_unreadable_created_is_None_not_zero(tmp_path):
    """None means CANNOT TELL and is skipped. Zero would read as 'brand new' and
    suppress the alert forever — the failure mode dressed as a fresh bead."""
    assert _bead_age_days({"created_at": "not-a-date"}, NOW) is None
    assert _bead_age_days({}, NOW) is None


# --- why there is no auto-classification (both candidates REFUTED on live data) --

def test_a_blocked_bead_with_NO_decision_label_is_still_re_surfaced(tmp_path):
    """The first refuted discriminator. 0 of 16 blocked beads on the live store
    carried a decision label — INCLUDING the 17-day P1 security specimen. A
    label-gated alerter is inert, which is worse than absent: it reports zero
    and looks healthy."""
    push = _Push()
    assert _alerter(tmp_path, [_row("degd", 17, labels=["security", "secrets"])],
                    push).sweep() == ["degd"]


def test_a_blocked_bead_whose_BLOCKER_CLOSED_is_re_surfaced_too(tmp_path):
    """The second refuted discriminator, and the more interesting one.
    `dependency_count` counts CLOSED dependencies, so a bead can read
    'blocked on work' while nothing holds it. Measured: one blocked bead's only
    dependency had closed weeks earlier.

    That case is the WORST one, not an excluded one — unblocked in fact, blocked
    on paper, invisible to everything. So it must alert."""
    push = _Push()
    row = _row("7p0", 36, labels=["ci", "deploy"])
    row["dependency_count"] = 1          # ...and that dependency is closed
    details = {"7p0": _detail(("already-done", "closed"))}
    assert _alerter(tmp_path, [row], push, details=details).sweep() == ["7p0"]
    assert "BLOCKED-ON-HUMAN" in push.msgs[0]


def test_open_dependency_is_classified_as_WORK_not_human(tmp_path):
    """Acceptance control: dependency status, not count, discriminates."""
    push = _Push()
    rows = [_row("work-gated", 17, labels=[])]
    details = {"work-gated": _detail(("done", "closed"), ("active", "open"))}
    assert _alerter(tmp_path, rows, push, details=details).sweep() == ["work-gated"]
    assert "BLOCKED-ON-WORK" in push.msgs[0]
    assert "active" in push.msgs[0]
    assert "BLOCKED-ON-HUMAN" not in push.msgs[0]


def test_no_dependency_is_classified_as_HUMAN_without_a_label(tmp_path):
    """Acceptance specimen: no hand-applied decision label is required."""
    push = _Push()
    rows = [_row("human-gated", 17, labels=[])]
    assert _alerter(tmp_path, rows, push).sweep() == ["human-gated"]
    assert "BLOCKED-ON-HUMAN" in push.msgs[0]
    assert "BLOCKED-ON-WORK" not in push.msgs[0]


# --- the sweep ----------------------------------------------------------------

def test_a_stale_human_blocked_bead_is_RE_SURFACED(tmp_path):
    push = _Push()
    got = _alerter(tmp_path, [_row("degd", 17)], push).sweep()
    assert got == ["degd"]
    m = push.msgs[0]
    assert "degd" in m and "17d" in m
    assert "UPPER bound" in m, "must not claim it was blocked for 17d — it claims created"


def test_a_FRESHLY_blocked_bead_is_NOT_shouted_about(tmp_path):
    """The discrimination control. Without it the alerter could fire on
    everything and the test above would still pass. A human may simply not have
    got to it yet — the alarm is for FORGOTTEN, not for pending."""
    push = _Push()
    assert _alerter(tmp_path, [_row("fresh", BLOCKED_MIN_AGE_DAYS - 1)], push).sweep() == []
    assert push.msgs == []


def test_it_does_not_re_nudge_every_pass(tmp_path):
    """tend runs every 5 minutes. A daily nudge is a nudge; a nudge every pass is
    noise about forgotten work, which is how work stays forgotten."""
    push = _Push()
    rows = [_row("degd", 17, labels=[])]
    assert _alerter(tmp_path, rows, push).sweep() == ["degd"]
    assert _alerter(tmp_path, rows, push).sweep() == [], "re-nudged on the very next pass"
    assert len(push.msgs) == 1
    # ...but a day later it comes back, because it is still stopped.
    later = _alerter(tmp_path, rows, push, now=NOW + 86400 * 1.5).sweep()
    assert later == ["degd"], "went silent again — the exact defect this exists for"


def test_a_decision_hold_is_reported_once_until_the_bead_changes(tmp_path):
    """aegis-y4so3: a classified human decision is a deliberate hold, not a
    forgotten bead that needs the same full re-triage every day."""
    push = _Push()
    rows = [_row("held", 17, labels=["decision-operator"])]
    assert _alerter(tmp_path, rows, push).sweep() == ["held"]
    assert "DELIBERATE HOLD" in push.msgs[0]
    assert "going stale" not in push.msgs[0]

    much_later = _alerter(tmp_path, rows, push, now=NOW + 30 * 86400)
    assert much_later.sweep() == []
    assert len(push.msgs) == 1

    rows[0]["updated_at"] = datetime.fromtimestamp(
        NOW + 31 * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
    changed = _alerter(tmp_path, rows, push, now=NOW + 31 * 86400)
    assert changed.sweep() == ["held"]
    assert len(push.msgs) == 2


def test_a_non_decision_block_keeps_the_daily_resurface_cadence(tmp_path):
    """Control: quieting acknowledged decisions must not hide ordinary blocks."""
    push = _Push()
    rows = [_row("forgotten", 17, labels=[])]
    assert _alerter(tmp_path, rows, push).sweep() == ["forgotten"]
    assert _alerter(tmp_path, rows, push, now=NOW + 1.5 * 86400).sweep() == ["forgotten"]
    assert len(push.msgs) == 2


def test_a_FAILED_push_is_not_ledgered(tmp_path):
    """A push that did not land must retry, not be recorded as delivered — the
    silent-success failure this fleet keeps paying for."""
    push = _Push(ok=False)
    assert _alerter(tmp_path, [_row("degd", 17)], push).sweep() == []
    assert _alerter(tmp_path, [_row("degd", 17)], _Push()).sweep() == ["degd"]


def test_it_FAILS_OPEN_when_the_store_cannot_be_read(tmp_path):
    """A broken re-surfacer must never break a tend pass."""
    def boom(): raise RuntimeError("bd is down")
    a = BlockedStaleAlerter(tmp_path, reg=None, panes=None, push=_Push(),
                              bd_blocked=boom, now=NOW)
    assert a.sweep() == []


# --- ordering: the headline case must not be buried (found in production) -----
#
# The first deploy sorted on AGE alone. On the live store that put four 36-40d
# P2s ahead of the 17-day P1 SECURITY bead the whole feature exists for — it came
# SIXTH and was held back by the per-pass cap. Simulation did not show this;
# watching a real pass did.

def test_a_P1_outranks_an_OLDER_P2(tmp_path):
    push = _Push()
    rows = [_row("old_p2", 40, prio=2), _row("degd", 17, prio=1)]
    got = _alerter(tmp_path, rows, push).sweep()
    assert got[0] == "degd", f"buried the P1 behind an older P2: {got}"


def test_age_still_breaks_ties_within_a_priority(tmp_path):
    """The control: priority must not flatten age, or every P2 becomes equal and
    the genuinely forgotten ones stop rising."""
    push = _Push()
    rows = [_row("newer", 10, prio=2), _row("older", 40, prio=2)]
    assert _alerter(tmp_path, rows, push).sweep() == ["older", "newer"]


def test_an_unparseable_priority_sorts_LAST_not_first(tmp_path):
    """A malformed row must not displace a real P1 — an unknown is not an
    emergency."""
    push = _Push()
    bad = _row("bad", 40, prio=None); bad["priority"] = "not-a-number"
    rows = [bad, _row("degd", 17, prio=1)]
    assert _alerter(tmp_path, rows, push).sweep()[0] == "degd"


# Seeds gates: an ACTIVE gate holds a blocked item. Four gated items were paged
# daily as having no blocker until their recheck date.

def _gated(*states, status="exact", deps=()):
    detail = _detail(*deps)
    detail["gates"] = {"status": status, "gates": [
        {"who": "vendor", "reason": "awaiting reply", "recheck_at": "2026-12-26",
         "state": state} for state in states]}
    return detail


def test_an_active_gate_is_a_blocker_and_is_NOT_alarmed(tmp_path):
    push = _Push()
    rows = [_row("held", 40, labels=())]
    got = _alerter(tmp_path, rows, push, details={"held": _gated("active")}).sweep()
    assert got == [] and push.msgs == []
    kind, blockers = _blocked_kind(_gated("active", "lapsed"))
    assert kind == "gate" and len(blockers) == 1
    assert "vendor" in blockers[0] and "2026-12-26" in blockers[0]


def test_only_lapsed_gates_still_alarm_as_no_blocker(tmp_path):
    push = _Push()
    rows = [_row("lapsed", 40, labels=())]
    got = _alerter(tmp_path, rows, push, details={"lapsed": _gated("lapsed")}).sweep()
    assert got == ["lapsed"] and "BLOCKED-ON-HUMAN" in push.msgs[0]


def test_unknown_gate_ledger_is_never_paged_as_no_blocker(tmp_path):
    push = _Push(); logs = []
    rows = [_row("murky", 40, labels=())]
    alerter = _alerter(tmp_path, rows, push, details={"murky": _gated(status="unknown")})
    alerter._log = logs.append
    assert alerter.sweep() == [] and push.msgs == []
    assert any("murky" in line and "UNKNOWN" in line for line in logs)
    assert _blocked_kind(_gated("pending"))[0] == "unknown"


def test_dependency_only_classification_is_unchanged_by_gate_support():
    assert _blocked_kind(_detail(("dep", "open"))) == ("work", ["dep"])
    assert _blocked_kind(_detail(("dep", "closed"))) == ("human", [])
    assert _blocked_kind(_gated("active", deps=[("dep", "open")])) == ("work", ["dep"])
    assert _blocked_kind(_gated()) == ("human", [])


def test_an_active_gate_with_all_deps_closed_is_NOT_misstatused(tmp_path):
    push = _Push()
    rows = [_row("gated", 40)]
    details = {"gated": _gated("active", deps=[("old", "closed")])}
    assert _misstatus(tmp_path, rows, details, push).sweep() == [] and push.msgs == []
    details = {"gated": _gated("lapsed", deps=[("old", "closed")])}
    assert _misstatus(tmp_path, rows, details, push).sweep() == ["gated"]


def test_the_four_gated_items_produce_no_false_pages_and_a_free_one_still_pages(tmp_path):
    push = _Push()
    held = ["held-1", "held-2", "held-3", "held-4"]
    rows = [_row(bid, 30, labels=()) for bid in held] + [_row("free", 30, labels=())]
    details = {bid: _gated("active") for bid in held}
    details["free"] = _gated("lapsed")
    assert _alerter(tmp_path, rows, push, details=details).sweep() == ["free"]


def _busy_alert(tmp_path, monkeypatch, state):
    from types import SimpleNamespace
    from test_delivery_custody import local, BUSY, QUEUED, BODY

    card = SimpleNamespace(name="admin", role="administrator", pane="test")
    reg = SimpleNamespace(all=lambda: SimpleNamespace(exact=lambda: [card]),
                          get=lambda name: card)
    panes, _ = local(monkeypatch, tmp_path, [BUSY])
    monkeypatch.setattr(panes, "exists", lambda pane: True)
    attempts, logs = [], []
    send = panes.send

    def synthetic_send(pane, text):
        attempts.append(text)
        if state == "queued":
            screen = QUEUED.replace(BODY, text)
            monkeypatch.setattr(panes, "capture", lambda *a, **kw: screen)
        return send(pane, text)

    monkeypatch.setattr(panes, "send", synthetic_send)

    def sweep(dep="dep", status="closed", *, show=None):
        return BlockedMisstatusAlerter(
            tmp_path, reg, panes, now=NOW, log=logs.append,
            bd_blocked=lambda: [_row("held", 1)],
            bd_show=show or (lambda bid: _detail((dep, status)))).sweep()

    assert sweep() == []
    [path] = (tmp_path / "delivery").glob("send-*.json")
    assert json.loads(path.read_text())["state"] == state
    return sweep, attempts, logs, path


@pytest.mark.parametrize("state", ["deferred", "queued"])
def test_misstatus_waits_for_late_delivery(tmp_path, monkeypatch, state):
    sweep, attempts, logs, path = _busy_alert(tmp_path, monkeypatch, state)
    assert sweep() == []
    assert len(attempts) == 1
    assert logs == ["blocked-misstatus: held delivery pending"]
    path.write_text(json.dumps(dict(json.loads(path.read_text()), state="delivered")))
    assert sweep() == ["held"]
    assert sweep() == []
    assert len(attempts) == 1


@pytest.mark.parametrize("state", ["orphaned", "cleared", "unknown", "missing"])
def test_misstatus_retries_lost_custody(tmp_path, monkeypatch, state):
    sweep, attempts, logs, path = _busy_alert(tmp_path, monkeypatch, "deferred")
    if state == "missing":
        path.unlink()
    else:
        path.write_text(json.dumps(dict(json.loads(path.read_text()), state=state)))
    assert sweep() == []
    assert len(attempts) == 2
    if state in ("unknown", "missing"):
        assert any("UNKNOWN" in line for line in logs)


@pytest.mark.parametrize("state", ["deferred", "queued"])
def test_misstatus_reentry_keeps_outstanding_send(tmp_path, monkeypatch, state):
    sweep, attempts, _, path = _busy_alert(tmp_path, monkeypatch, state)
    assert sweep(status="open") == []
    assert sweep() == []
    assert len(attempts) == 1
    path.write_text(json.dumps(dict(json.loads(path.read_text()), state="delivered")))
    assert sweep() == ["held"]
    assert sweep() == []
    assert len(attempts) == 1


@pytest.mark.parametrize("state", ["deferred", "queued"])
def test_misstatus_receipts_follow_closed_dependencies(tmp_path, monkeypatch, state):
    sweep, attempts, _, path = _busy_alert(tmp_path, monkeypatch, state)
    assert sweep("replacement") == []
    assert len(attempts) == 2 and "(replacement)" in attempts[-1]
    assert sweep() == []
    assert len(attempts) == 2
    path.write_text(json.dumps(dict(json.loads(path.read_text()), state="delivered")))
    [other] = set(path.parent.glob("send-*.json")) - {path}
    other.write_text(json.dumps(dict(json.loads(other.read_text()), state="orphaned")))
    assert sweep("replacement") == []
    assert len(attempts) == 3 and "(replacement)" in attempts[-1]


def test_misstatus_late_delivery_cannot_credit_replacement(tmp_path, monkeypatch):
    sweep, attempts, _, path = _busy_alert(tmp_path, monkeypatch, "queued")
    path.write_text(json.dumps(dict(json.loads(path.read_text()), state="delivered")))
    assert sweep("replacement") == []
    assert len(attempts) == 2 and "(replacement)" in attempts[-1]
    [other] = set(path.parent.glob("send-*.json")) - {path}
    other.write_text(json.dumps(dict(json.loads(other.read_text()), state="delivered")))
    assert sweep("replacement") == ["held"]
    assert sweep("replacement") == []
    assert len(attempts) == 2


@pytest.mark.parametrize("state", ["queued", "deferred"])
@pytest.mark.parametrize("inspection", ["show error", "unknown gate"])
def test_misstatus_delivery_during_unreadable_inspection(
        tmp_path, monkeypatch, state, inspection):
    sweep, attempts, logs, path = _busy_alert(tmp_path, monkeypatch, state)
    path.write_text(json.dumps(dict(json.loads(path.read_text()), state="delivered")))

    def unreadable(bid):
        if inspection == "show error":
            raise OSError("unavailable")
        return _gated("pending", deps=[("dep", "closed")])

    assert sweep(show=unreadable) == []
    assert ("could not inspect" if inspection == "show error" else "UNKNOWN") in logs[-1]
    assert sweep() == []
    assert len(attempts) == 1
    assert sweep("replacement") == []
    assert len(attempts) == 2 and "(replacement)" in attempts[-1]
