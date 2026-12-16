"""aegis-dj67: an ended ephemeral job releases an item that still names it."""
from types import SimpleNamespace

import pytest

from shantytown import cli


class Tracker:
    def __init__(self, assignee, revision=3, fail=None):
        self.row = SimpleNamespace(id="it-1", assignee=assignee, revision=revision, status="in_progress")
        self.fail, self.updates = fail, []

    def get(self, item):
        if self.fail == "read":
            raise OSError("tracker down")
        return self.row if item == "it-1" else None

    def update(self, item, *, assignee, if_revision):
        self.updates.append((item, assignee, if_revision))
        if self.fail == "write":
            raise RuntimeError("write unproven")
        if if_revision != self.row.revision:
            raise RuntimeError("revision moved")
        self.row.assignee, self.row.revision = assignee, self.row.revision + 1


@pytest.fixture
def tracker(monkeypatch):
    def install(t):
        monkeypatch.setattr(cli, "_tracker", lambda a, *rest: t)
        return t
    return install


REC = {"item": "it-1", "name": "eph-task-abc123"}


def test_own_assignee_is_cleared_with_a_revision_guard_and_status_kept(tracker):
    t = tracker(Tracker("eph-task-abc123"))
    assert cli._spawn_release_assignee(None, REC) is None
    assert t.updates == [("it-1", "", 3)]
    assert t.row.assignee == "" and t.row.status == "in_progress"


@pytest.mark.parametrize("owner", ["tim", "eph-task-other1", "", None])
def test_an_item_held_by_anyone_else_is_untouched(tracker, owner):
    t = tracker(Tracker(owner))
    assert cli._spawn_release_assignee(None, REC) is None
    assert t.updates == []


@pytest.mark.parametrize("rec", [{}, {"item": "it-1"}, {"name": "eph-task-abc123"}, None])
def test_no_item_or_name_reads_nothing(tracker, rec):
    t = tracker(Tracker("eph-task-abc123", fail="read"))
    assert cli._spawn_release_assignee(None, rec) is None


@pytest.mark.parametrize("fail", ["read", "write"])
def test_a_tracker_failure_is_reported_not_raised(tracker, fail):
    tracker(Tracker("eph-task-abc123", fail=fail))
    problem = cli._spawn_release_assignee(None, REC)
    assert problem and "UNKNOWN" in problem and "eph-task-abc123" in problem


def test_every_spawn_end_path_releases():
    import inspect
    # The normal ending and the interrupted-teardown branch both release.
    assert inspect.getsource(cli._spawn_end).count("_spawn_release_assignee(") == 2
