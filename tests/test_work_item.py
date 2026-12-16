from argparse import Namespace

import pytest

from shantytown.files import FilesTracker
from shantytown.protocols import WorkItem
from shantytown import work_item


def args(item, action, **values):
    return Namespace(item=item, item_action=action, dry_run=False,
                     **values)


def test_files_show_update_comment_close_with_terminal_evidence(tmp_path):
    tracker = FilesTracker(tmp_path / "items")
    item = tracker.create("controlled fixture")
    body = tmp_path / "reason.txt"
    body.write_text("Measured failure 1 -> 0")
    assert work_item.command(args(item.id, "show"), tracker)["id"] == item.id
    work_item.command(args(item.id, "update", status="in_progress"), tracker)
    assert tracker.get(item.id).status == "in_progress"
    work_item.command(args(item.id, "comment", file=body), tracker)
    result = work_item.command(args(item.id, "close", reason_file=body), tracker)
    assert result["result"] == "verified"
    assert tracker.get(item.id).close_reason == body.read_text()


def test_wrong_id_response_refuses_before_any_write():
    class Wrong:
        def get(self, item_id):
            return WorkItem("another-id")
        def update(self, *args, **kwargs):
            pytest.fail("must not write")
    with pytest.raises(ValueError, match="different"):
        work_item.command(args("known-id", "update", status="open"), Wrong())


def test_indeterminate_update_never_retries():
    class Unknown:
        calls = 0
        def get(self, item_id):
            return WorkItem(item_id)
        def update(self, *args, **kwargs):
            self.calls += 1
            raise TimeoutError("may have committed")
    tracker = Unknown()
    with pytest.raises(TimeoutError):
        work_item.command(args("known-id", "update", status="in_progress"), tracker)
    assert tracker.calls == 1


def test_dry_run_close_does_not_touch_terminal_state(tmp_path):
    tracker = FilesTracker(tmp_path / "items")
    item = tracker.create("control")
    body = tmp_path / "reason.txt"; body.write_text("proof")
    values = args(item.id, "close", reason_file=body)
    values.dry_run = True
    work_item.command(values, tracker)
    assert tracker.get(item.id).status == "open"


def test_tracker_protocol_is_still_three_methods():
    from shantytown.protocols import Tracker
    assert {name for name in Tracker.__dict__ if not name.startswith("_")} == {
        "get", "update", "create"}


@pytest.mark.parametrize("dry_run", [False, True])
def test_non_ask_unblocks_refuses_before_any_write(dry_run):
    class Controlled:
        def get(self, item_id):
            return WorkItem(item_id, issue_type="task")

        def update(self, *args, **kwargs):
            pytest.fail("non-Ask --unblocks must never write")

    operation = args("blocker-1", "update", unblocks="dependent-2")
    operation.dry_run = dry_run
    with pytest.raises(ValueError, match="Ask-only.*sd dep add dependent-2 blocker-1"):
        work_item.command(operation, Controlled())


@pytest.mark.parametrize("existing_type,new_type", [("ask", None), ("task", "ask")])
def test_ask_unblocks_still_accepts_metadata(tmp_path, existing_type, new_type):
    tracker = FilesTracker(tmp_path / "items")
    item = tracker.create("controlled fixture", issue_type=existing_type)
    result = work_item.command(args(item.id, "update", unblocks="dependent-2",
                                    issue_type=new_type), tracker)
    assert result["result"] == "verified"
    assert tracker.get(item.id).unblocks == "dependent-2"


@pytest.mark.parametrize("envelope,verified", [
    ({"text": "exact body"}, True),
    ({"body": "exact body"}, True),
    ({"content": "exact body"}, True),
    ({"text": "exact body", "body": "exact body"}, True),
    ({"text": "different body"}, False),
    ({}, False),
    ({"text": None}, False),
    ({"text": "exact body", "body": "different body"}, False),
    ({"text": "exact body", "content": None}, False),
])
def test_native_sd_comment_transport_verifies_exact_text_once(
        tmp_path, envelope, verified):
    import json
    from subprocess import CompletedProcess
    from shantytown.sd import SdTracker

    class Controlled(SdTracker):
        def __init__(self):
            self.rows = []
            self.writes = 0

        def get(self, item_id):
            return WorkItem(item_id)

        def _bd_for(self, item_id, *command):
            if command[:2] == ("comments", "add"):
                assert command[2] == item_id
                assert command[3] == "--file"
                from pathlib import Path
                assert Path(command[4]).read_text() == "exact body"
                self.writes += 1
                self.rows.append(envelope)
                return CompletedProcess(command, 0, "{}", "")
            assert command == ("comments", item_id, "--json")
            return CompletedProcess(command, 0, json.dumps(self.rows), "")

    tracker = Controlled()
    body = tmp_path / "comment.txt"
    body.write_text("exact body")
    operation = args("known-id", "comment", file=body)
    if verified:
        assert work_item.command(operation, tracker)["comment"] == "verified"
    else:
        with pytest.raises(RuntimeError, match="verify exact readback before retrying"):
            work_item.command(operation, tracker)
    assert tracker.writes == 1


def test_files_comment_write_fault_preserves_entire_item(tmp_path, monkeypatch):
    import errno
    from pathlib import Path
    tracker = FilesTracker(tmp_path / "items")
    item = tracker.create("owned fault control")
    target = tracker._path(item.id)
    before = target.read_bytes()
    body = tmp_path / "body.txt"
    body.write_text("exact comment")
    original = Path.write_text
    calls = []

    def fail(path, *values, **options):
        if path.parent == target.parent:
            calls.append(path)
            with path.open("w"):
                pass
            raise OSError(errno.ENOSPC, "owned write fault")
        return original(path, *values, **options)

    monkeypatch.setattr(Path, "write_text", fail)
    with pytest.raises(OSError, match="owned write fault"):
        work_item.command(args(item.id, "comment", file=body), tracker)
    assert len(calls) == 1
    assert target.read_bytes() == before


class _AdmissionTracker(FilesTracker):
    """FilesTracker that carries agent_context the way native sd reads do."""
    context = None

    def get(self, item_id):
        from dataclasses import replace
        return replace(super().get(item_id), agent_context=self.context)


def _admission(phase):
    import json
    return json.dumps({"deploy_admission": {
        "schema": "aegis.deploy-admission/v1", "phase": phase}})


@pytest.mark.parametrize("context,match", [
    (_admission("planned"), "phase is planned.*cancel"),
    (_admission("inflight"), "phase is inflight.*resolve"),
    ('{"deploy_admission": "garbled"}', "phase is UNKNOWN"),
    ("{not json", "agent context is UNKNOWN"),
])
def test_close_refuses_open_deploy_admission(tmp_path, context, match):
    # aegis-1z0: aegis-pwqj was closed while "planned" and held all CD.
    tracker = _AdmissionTracker(tmp_path / "items")
    item = tracker.create("deploy operation", labels=["deploy-operation"])
    tracker.context = context
    body = tmp_path / "reason.txt"; body.write_text("done")
    with pytest.raises(ValueError, match=match):
        work_item.command(args(item.id, "close", reason_file=body), tracker)
    assert tracker.get(item.id).status == "open"


@pytest.mark.parametrize("context", [
    _admission("drained"), _admission("cancelled"), None, '{"other": 1}'])
def test_close_admits_terminal_or_absent_admission(tmp_path, context):
    tracker = _AdmissionTracker(tmp_path / "items")
    item = tracker.create("deploy operation")
    tracker.context = context
    body = tmp_path / "reason.txt"; body.write_text("done")
    work_item.command(args(item.id, "close", reason_file=body), tracker)
    assert tracker.get(item.id).status == "closed"


def test_progress_and_comment_need_no_controller_capacity_lock(tmp_path, monkeypatch):
    from shantytown import plate_capacity
    tracker = FilesTracker(tmp_path / 'items')
    item = tracker.create('held work', assignee='worker')
    plate_capacity.guard_producers(tracker, lambda *args: None)
    def readonly(*args, **kwargs):
        raise OSError(30, 'Read-only file system')
    assert not hasattr(plate_capacity, 'assignment_lock')
    work_item.command(args(item.id, 'update', status='in_progress'), tracker)
    body = tmp_path / 'comment.txt'
    body.write_text('progress observed')
    work_item.command(args(item.id, 'comment', file=body), tracker)
    assert tracker.get(item.id).status == 'in_progress'
    work_item.command(args(item.id, 'update', assignee='another'), tracker)
    assert tracker.get(item.id).assignee == 'another'
