"""Remote deferral needs exact fields, not the SDK's comment hydration."""
import json
import subprocess

import pytest

from shantytown import seeds_item
from shantytown.dispatch import DeferRefused, DeferUnconfirmed, TrackerWriteLost
from shantytown.protocols import WorkItem, blocker_kind
from shantytown.sd import SdTracker
from test_defer_timeout import PartialBr, dispatcher as base_dispatcher


def dispatcher(tmp_path, tracker):
    result = base_dispatcher(tmp_path, tracker)
    result.external_defer = tracker.prepare_external_defer
    return result


class NativePartial(PartialBr, SdTracker):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.quipu = 'https://example.org/quipu'
        self.row.update(assignee="owner", gates={"status": "exact", "gates": []})
        self.calls = []
        self.wrong = False
        self.hydrations = 0
        self.field_reads = 0

    def _bd_for(self, item_id, *args):
        self.calls.append(args)
        if args == ("show", item_id, "--comments-limit", "0", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps([self.row]), "")
        if args[0] == "blockers":
            assert args[1:3] in (("gate", item_id), ("ungate", item_id))
            assert "resume_when:" in self.row["notes"]
            self.writes.append(args)
            if args[1] == "ungate":
                self.row["gates"]["gates"].clear()
                if self.row["status"] == "blocked":
                    self.row["status"] = "open"
                return subprocess.CompletedProcess(args, 0, "", "")
            opts = dict(arg.split("=", 1) for arg in args if "=" in arg)
            # Measured on sd 0.43.1: a gate projects blocked only from open.
            if self.row["status"] == "open":
                self.row["status"] = "blocked"
            self.row["gates"]["gates"].append(dict(
                state="active", who=opts["--who"], reason=opts["--reason"],
                recheck_at="2099-01-02" if self.wrong else opts["--recheck-at"]))
            if self.fail_write == len(self.writes):
                raise subprocess.TimeoutExpired("gate", 30)
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == 'show':
            self.hydrations += 1
            raise subprocess.TimeoutExpired('SDK comment hydration', 30)
        result = super()._bd_for(item_id, *args)
        if "--status=open" in args and not any(a.startswith("--defer=") for a in args):
            # Measured on sd 0.43.1: reopening clears the date deferral.
            self.row.pop("defer_until", None)
        return result

    def fields(self, item_id):
        self.field_reads += 1
        assert item_id == 'item-1'
        row = self.row
        return WorkItem(id=item_id, title=row['title'], status=row['status'],
            assignee=row["assignee"], priority=row['priority'], notes=row.get('notes'),
            defer_until=row.get('defer_until'), labels=tuple(row['labels']),
            blocker_kind=blocker_kind(row['labels']))


def native(monkeypatch, **kwargs):
    tracker = NativePartial(**kwargs)
    monkeypatch.setattr(seeds_item, 'read_item', lambda t, key: t.fields(key))
    return tracker


def test_native_defer_never_hydrates_sdk_comments_including_notes_merge(tmp_path, monkeypatch):
    t = native(monkeypatch)
    t.row['notes'] = 'preserve this history'
    result = dispatcher(tmp_path, t).defer('item-1', 'external',
        'wait for publication\nresume_when: release:example/project@v1.2.3',
        until='2099-01-01')
    assert not result.noop
    assert t.row['status'] == 'blocked'
    assert 'preserve this history' in t.row['notes']
    assert t.row['labels'] == []
    assert len(t.writes) == 2
    assert t.field_reads >= 4  # initial, notes preimage, prepared and final reads
    assert t.hydrations == 0


def test_native_unreadable_fields_never_fall_back_or_write(tmp_path, monkeypatch):
    t = native(monkeypatch)
    def fail(*args):
        raise ValueError('incomplete native fields')
    monkeypatch.setattr(seeds_item, 'read_item', fail)
    with pytest.raises(ValueError, match='incomplete native fields'):
        dispatcher(tmp_path, t).defer('item-1', 'external', 'wait', until='2099-01-01')
    assert t.writes == []
    assert t.hydrations == 0


def test_native_timeout_after_commit_preserves_condition_without_retry(tmp_path, monkeypatch):
    t = native(monkeypatch, fail_write=2, after_commit=True)
    with pytest.raises(DeferUnconfirmed, match='No automatic retry'):
        dispatcher(tmp_path, t).defer('item-1', 'external', 'wait', until='2099-01-01')
    assert t.calls[-1][0] == "show"
    assert len(t.writes) == 2
    assert t.row['defer_until'] == '2099-01-01'
    assert t.hydrations == 0


def test_native_missing_prepared_notes_does_not_hide_work(tmp_path, monkeypatch):
    t = native(monkeypatch, drop='--notes')
    with pytest.raises(TrackerWriteLost):
        dispatcher(tmp_path, t).defer('item-1', 'external', 'wait', until='2099-01-01')
    assert len(t.writes) == 1
    assert t.row['status'] == 'open'
    assert t.hydrations == 0


def defer(tmp_path, tracker, **kw):
    return dispatcher(tmp_path, tracker).defer(
        "item-1", "external", "provider response", until="2099-01-01", **kw)


def test_gate_verified_once_and_dry_run_is_read_only(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    assert defer(tmp_path, tracker, dry_run=True).gate_owner == "owner"
    assert all(call[0] == "show" for call in tracker.calls)
    assert not defer(tmp_path, tracker).noop
    assert defer(tmp_path, tracker).noop
    assert sum(call[0] == "blockers" for call in tracker.calls) == 1


def test_foreign_gate_preserved_before_staging_notes(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    tracker.row["gates"]["gates"].append(dict(state="active", reason="independent decision"))
    with pytest.raises(DeferRefused, match="unrelated"):
        defer(tmp_path, tracker)
    assert all(call[0] == "show" for call in tracker.calls)


def test_wrong_recheck_cannot_confirm_success(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    tracker.wrong = True
    with pytest.raises(TrackerWriteLost):
        defer(tmp_path, tracker)


def test_another_owners_gate_is_preserved(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    defer(tmp_path, tracker)
    before = list(tracker.writes)
    with pytest.raises(DeferRefused, match="another caller"):
        defer(tmp_path, tracker, gate_authority="other")
    assert tracker.writes == before


def test_past_recheck_refused_before_notes_change(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    with pytest.raises(DeferRefused, match="future recheck"):
        dispatcher(tmp_path, tracker).defer("item-1", "external", "wait", until="2000-01-01")
    assert not tracker.writes


def test_repair_missing_marker_preserves_matching_gate(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    defer(tmp_path, tracker)
    marker, = [line for line in tracker.row["notes"].splitlines()
               if line.startswith("resume_when:")]
    tracker.row["notes"] = tracker.row["notes"].replace(marker, "")
    tracker.calls.clear()

    assert not defer(tmp_path, tracker).noop
    assert tracker.row["notes"].splitlines().count(marker) == 1
    assert not any(call[0] == "blockers" for call in tracker.calls)
    assert tracker.calls[-1][0] == "show"


@pytest.mark.parametrize("output", ["{", "[]", "[{}, {}]"])
def test_unreadable_gate_is_unknown_before_writes(tmp_path, monkeypatch, output):
    tracker = native(monkeypatch)

    def unreadable(item_id, *args):
        assert args[0] == "show"
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(tracker, "_bd_for", unreadable)
    with pytest.raises(DeferUnconfirmed, match="external gate UNKNOWN"):
        defer(tmp_path, tracker)
    assert not tracker.writes


def test_gate_lost_during_marker_repair_is_unconfirmed(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    defer(tmp_path, tracker)
    tracker.row["notes"] = ""
    tracker.calls.clear()
    read_gate = tracker._gate_state

    def lose_gate_after_staging(item_id):
        if "resume_when:" in tracker.row["notes"]:
            tracker.row["gates"]["gates"].clear()
        return read_gate(item_id)

    monkeypatch.setattr(tracker, "_gate_state", lose_gate_after_staging)
    with pytest.raises(DeferUnconfirmed, match="changed during deferral"):
        defer(tmp_path, tracker)
    assert not any(call[0] == "blockers" for call in tracker.calls)


@pytest.mark.parametrize("owned", [True, False])
@pytest.mark.parametrize("record", [
    {"state": None}, {"state": "unknown"}, {"state": "unexpected"},
    {"state": []}, {}, None,
])
def test_indeterminate_gate_stops_redefer_before_writes(tmp_path, monkeypatch, owned, record):
    tracker = native(monkeypatch)
    if owned:
        defer(tmp_path, tracker)
    tracker.row["gates"]["gates"].append(record)
    tracker.calls.clear()
    tracker.writes.clear()

    with pytest.raises(DeferUnconfirmed, match="external gate UNKNOWN"):
        dispatcher(tmp_path, tracker).defer(
            "item-1", "external", "provider response", until="2099-01-02")
    assert not tracker.writes
    assert all(call[0] == "show" for call in tracker.calls)


def test_lapsed_gate_allows_new_deferral(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    tracker.row["gates"]["gates"].append({"state": "lapsed"})
    assert not defer(tmp_path, tracker).noop
    assert [call[1] for call in tracker.calls if call[0] == "blockers"] == ["gate"]


@pytest.mark.parametrize("status", ["in_progress", "hooked"])
def test_active_item_released_before_gate_reads_back_blocked(tmp_path, monkeypatch, status):
    tracker = native(monkeypatch)
    tracker.row["status"] = status
    defer(tmp_path, tracker)
    assert tracker.row["status"] == "blocked"
    assert tracker.row["defer_until"] == "2099-01-01"
    assert "--status=open" in tracker.writes[0]
    assert tracker.external_blocker_kind(tracker.fields("item-1")) == "blocked:external"


def test_gate_left_on_an_active_item_is_replaced_until_blocked(tmp_path, monkeypatch):
    tracker = native(monkeypatch)
    tracker.row["status"] = "in_progress"
    defer(tmp_path, tracker)
    # The reported state: a matching active gate that never projected blocked.
    tracker.row["status"] = "in_progress"
    tracker.calls.clear()
    assert not defer(tmp_path, tracker).noop
    assert [call[1] for call in tracker.calls if call[0] == "blockers"] == ["ungate", "gate"]
    assert tracker.row["status"] == "blocked"


def test_unreleased_active_item_never_reaches_the_gate(tmp_path, monkeypatch):
    tracker = native(monkeypatch, drop="--status")
    tracker.row["status"] = "in_progress"
    with pytest.raises(TrackerWriteLost):
        defer(tmp_path, tracker)
    assert not any(call[0] == "blockers" for call in tracker.calls)


@pytest.mark.parametrize("status,gates", [
    ("in_progress", [{"state": "active", "reason": "st work defer external: x"}]),
    ("blocked", [{"state": "lapsed"}]),
    ("blocked", []),
])
def test_blocker_kind_requires_blocked_status_and_active_gate(monkeypatch, status, gates):
    tracker = native(monkeypatch)
    tracker.row.update(status=status, gates={"status": "exact", "gates": gates})
    assert tracker.external_blocker_kind(tracker.fields("item-1")) is None


def test_unreadable_gate_ledger_never_claims_external(monkeypatch):
    tracker = native(monkeypatch)
    tracker.row.update(status="blocked", gates={"status": "partial", "gates": []})
    assert tracker.external_blocker_kind(tracker.fields("item-1")) is None
