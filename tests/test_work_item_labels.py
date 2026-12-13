"""Single-item edits and repository coverage over a captured sample."""
import json
from argparse import Namespace
from subprocess import CompletedProcess

import pytest

from shantytown import cli, work_item, work_labels
from shantytown.br import UpdateConflict
from shantytown.files import FilesTracker
from shantytown.protocols import WorkItem
from shantytown.sd import SdTracker


def edit(item, add=(), remove=(), **kw):
    return Namespace(item=item, item_action="update", add_label=add,
                     remove_label=remove, dry_run=False, **kw)


def test_saved_rows_one_verified_mapping(tmp_path, monkeypatch, capsys):
    tracker = FilesTracker(tmp_path / "items")
    item = tracker.create("confirmed owner/project", labels=["keep"])
    rows = [dict(id=f"sample-{i}", priority=1 if i < 77 else 2,
                 labels=["no-repo"] if i < 67 else ["keep"] if i < 71 or 77 <= i < 94
                 else ["repo:owner/other"]) for i in range(240)]
    rows[77]["id"] = item.id
    path = tmp_path / "rows.json"
    monkeypatch.setattr(cli, "_tracker", lambda _: pytest.fail("unexpected board read"))

    def counts(payload):
        path.write_text(json.dumps(payload))
        assert cli.main(["--root", str(tmp_path), "work", "triage", "--repo-labels", str(path)]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["total"] == 240 and result["urgent_unclassified"] == 4
        return result["missing"], result["exempt"], result["unclassified"]

    assert counts(rows) == (88, 67, 21)
    request = edit(item.id, ["repo:owner/project"], if_revision=item.revision)
    assert work_item.command(request, tracker)["result"] == "verified"
    after = tracker.get(item.id)
    assert set(after.labels) == {"keep", "repo:owner/project"}
    rows[77]["labels"] = after.labels
    assert counts({"issues": rows, "has_more": True}) == (87, 67, 20)
    work_item.command(edit(item.id, ["repo:owner/project"]), tracker)
    assert tracker.get(item.id).revision == after.revision
    tracker.update(item.id, labels=["peer", *after.labels])
    with pytest.raises(UpdateConflict):
        work_item.command(edit(item.id, remove=["keep"], if_revision=after.revision), tracker)
    assert "peer" in tracker.get(item.id).labels


class Native(SdTracker):
    def __init__(self):
        self.labels = ("keep", "no-repo")
        self.calls = []

    def get(self, item_id):
        return WorkItem(item_id, labels=self.labels, revision=7 + len(self.calls))

    def _bd_for(self, item_id, *args):
        self.calls.append(args)
        self.labels = ("repo:owner/project", "keep", "velocity")
        return CompletedProcess(args, 0, "{}", "")


def test_native_delta_one_guarded_write(monkeypatch, capsys):
    tracker = Native()
    monkeypatch.setattr(cli, "_tracker", lambda _: tracker)
    assert cli.main(["work", "item", "update", "one", "--add-label", "velocity",
                     "--remove-label", "no-repo", "--add-label", "repo:owner/project"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "verified"
    call, = tracker.calls
    assert call[:2] == ("update", "one")
    assert set(call[2:]) == {"--if-revision=7", "--json", "--add-label=velocity",
                             "--remove-label=no-repo", "--add-label=repo:owner/project"}


def test_unrelated_label_loss_fails_readback():
    tracker = Native()
    tracker.labels += ("peer",)
    with pytest.raises(RuntimeError, match="readback"):
        work_item.command(edit("one", ["velocity", "repo:owner/project"], ["no-repo"]), tracker)
    assert len(tracker.calls) == 1


@pytest.mark.parametrize("add,remove", [([""], []), (["a,b"], []), (["x"], ["x"]),
                                         (["repo:owner/project"], []), (["repo:"], ["no-repo"])])
def test_invalid_or_conflicting_labels_do_not_write(add, remove):
    tracker = Native()
    with pytest.raises(ValueError, match="label"):
        work_item.command(edit("one", add, remove), tracker)
    assert not tracker.calls


def test_conflicting_evidence_is_visible():
    rows = [dict(id="one", priority=0, labels=["no-repo", "repo:a"]),
            dict(id="two", priority=1, labels=["repo:a", "repo:b"])]
    assert work_labels.repo_label_counts(rows)["conflicts"] == ["one", "two"]


def test_file_guard_rejects_peer_between_read_and_submit(tmp_path, monkeypatch):
    tracker = FilesTracker(tmp_path)
    item = tracker.create("one", labels=["keep"])
    update = tracker.update

    def race(ident, **fields):
        update(ident, labels=["keep", "peer"])
        update(ident, **fields)

    monkeypatch.setattr(tracker, "update", race)
    with pytest.raises(UpdateConflict):
        work_item.command(edit(item.id, ["repo:owner/project"]), tracker)
    assert tracker.get(item.id).labels == ("keep", "peer")


def test_remove_only_dry_run_and_replay(tmp_path):
    tracker = FilesTracker(tmp_path)
    item = tracker.create("one", labels=["keep", "drop"])
    request = edit(item.id, remove=["drop", "drop"])
    request.dry_run = True
    assert work_item.command(request, tracker)["fields"]["labels"] == ("keep",)
    assert tracker.get(item.id) == item
    request.dry_run = False
    for _ in range(2):
        assert work_item.command(request, tracker)["result"] == "verified"
        assert tracker.get(item.id).revision == item.revision + 1
        assert tracker.get(item.id).labels == ("keep",)


def test_guard_required_and_wrong_verb_refused():
    tracker = Native()
    tracker.get = lambda item: WorkItem(item)
    request = edit("one", ["x"])
    with pytest.raises(ValueError, match="revision"):
        work_item.command(request, tracker)
    request.item_action = "close"
    with pytest.raises(ValueError, match="update"):
        work_item.command(request, tracker)
    assert tracker.calls == []


@pytest.mark.parametrize("rows", [
    [{"id": "one", "priority": 0}],
    [{"id": "one", "labels": [], "priority": True}],
    [{"id": "one", "labels": "no-repo", "priority": 0}],
    [{"id": "one", "labels": [], "priority": 0}] * 2,
    [{"id": str(i), "labels": [], "priority": 0} for i in range(1001)],
], ids=["missing-labels", "bad-priority", "scalar-labels", "duplicate", "oversized"])
def test_invalid_sample_refuses(rows):
    with pytest.raises(ValueError):
        work_labels.repo_label_counts(rows)


def test_unsupported_backend_cannot_drop_label_guard():
    with pytest.raises(ValueError, match="unguarded"):
        work_item.command(edit("one", ["x"]), object())


def test_label_update_on_active_item_needs_no_board_scan(tmp_path, monkeypatch):
    from shantytown import plate_capacity

    tracker = FilesTracker(tmp_path)
    item = tracker.create("one", assignee="worker", status="in_progress")
    monkeypatch.setattr(plate_capacity, "ensure_room", lambda *a, **kw: pytest.fail("new scan"))
    work_item.command(edit(item.id, ["repo:owner/project"]), tracker)
    assert tracker.get(item.id).labels == ("repo:owner/project",)
