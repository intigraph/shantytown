"""`st work item show` and the projected alarm snapshot count active gates."""
import json
from subprocess import CompletedProcess

from shantytown import work_item
from shantytown.sd import SdTracker


def _tracker(row):
    tracker = object.__new__(SdTracker)
    tracker.calls = []

    def read(item_id, *args):
        tracker.calls.append(args)
        return CompletedProcess(args, 0, json.dumps([dict(row, id=item_id)]), '')
    tracker._bd_for = read
    return tracker


def _show(tracker):
    return work_item.command(type('Args', (), {'item': 'gated', 'item_action': 'show'})(), tracker)


def _row(gates, status="blocked"):
    return {'title': 'fixture', 'status': status, 'dependencies': [], 'gates': gates}


GATE = {'who': 'vendor', 'reason': 'awaiting reply', 'recheck_at': '2026-12-26',
        'actor': 'lead', 'created_at': '2026-12-01', 'state': 'active'}


def test_active_gate_is_listed_in_open_blockers_with_its_details():
    shown = _show(_tracker(_row({'status': 'exact', 'gates': [GATE]})))
    assert shown['open_blockers'] == ['gate:vendor']
    assert shown['gates'] == [{'who': 'vendor', 'reason': 'awaiting reply',
                               'recheck_at': '2026-12-26', 'state': 'active'}]
    assert shown['blockers_status'] == 'exact'


def test_lapsed_gate_is_shown_but_does_not_hold():
    shown = _show(_tracker(_row({'status': 'exact', 'gates': [dict(GATE, state='lapsed')]})))
    assert shown['open_blockers'] == [] and shown['gates'][0]['state'] == 'lapsed'


def test_unknown_gate_ledger_makes_the_blocker_set_UNKNOWN():
    shown = _show(_tracker(_row({'status': 'unknown', 'gates': []})))
    assert shown['blockers_status'] == 'UNKNOWN' and shown['open_blockers'] == []


def test_unreadable_show_makes_the_gate_ledger_UNKNOWN():
    tracker = object.__new__(SdTracker)
    tracker._bd_for = lambda item_id, *args: CompletedProcess(args, 1, '', 'boom')
    assert tracker.gate_ledger('x') == {'status': 'unknown'}


def test_open_item_needs_no_extra_gate_read():
    tracker = _tracker(_row({'status': 'exact', 'gates': []}, status='open'))
    shown = _show(tracker)
    assert 'gates' not in shown and len(tracker.calls) == 1


def test_projected_snapshot_reads_gates_only_when_no_dependency_holds(monkeypatch):
    from shantytown import board_rank, seeds_plate
    tracker = _tracker(_row({'status': 'exact', 'gates': [GATE]}))
    monkeypatch.setattr(SdTracker, '_use_remote_projection', lambda self: True)
    monkeypatch.setattr(SdTracker, 'prove_store', lambda self: None, raising=False)
    tracker.timeout = 5
    rows = [{'id': 'gated'}, {'id': 'working'}]
    monkeypatch.setattr(seeds_plate, 'blocked_alert_rows', lambda proof, timeout: rows)
    monkeypatch.setattr(board_rank, 'dependency_states', lambda t, batch, per_item: {
        'gated': {}, 'working': {'dep': 'open'}})
    got, show = tracker.blocked_alert_snapshot()
    assert show('gated')['gates']['gates'][0]['state'] == 'active'
    assert 'gates' not in show('working')
    assert len(tracker.calls) == 1
