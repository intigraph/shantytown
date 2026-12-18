"""A launch reads its item ONCE; every spawn-time reader shares that row.

The server measured a median of about 47 Seeds requests per job launch, from
separate reads of the same item: `sd show`, `sd comments list`, a newest-comments
query, a lead-comments query and two more item reads for the grant. These
tests pin the single read and show the shared answers equal the old ones.
"""
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import grants, job_context as context, seeds_plate, work_context
from shantytown.sd import SdTracker

ITEM = "fixture-7"
BOARD = "https://example.invalid/board"


def _comment(position, author, text, when=None):
    return {"id": position, "issue_id": ITEM, "author": author, "text": text,
            "created_at": when or f"2026-12-16T15:{position:02d}:00Z"}


def _row(comments, **extra):
    row = {"id": ITEM, "title": "one launch read", "status": "open", "assignee": "lead",
           "labels": ["bug"], "revision": 4, "metadata": {"pinned": "yes"},
           "dependencies": [{"id": "fixture-1", "dependency_type": "parent-child"}],
           "comments": comments, "comments_total": len(comments), "comments_folded": 0}
    return dict(row, **extra)


COMMENTS = [
    _comment(1, "lead", "oldest ruling"),
    _comment(2, "worker", "progress note " + "x" * 300),
    _comment(3, "admin", "é" * 3000),
    _comment(4, "lead", "newest ruling"),
    _comment(5, "worker", "newest note"),
]


class Tracker(SdTracker):
    """A real SdTracker whose sd child is a recorded fake."""

    def __init__(self, raw):
        super().__init__(prefix="fixture")
        self.quipu = "http://quipu.invalid"
        self.calls = []
        self.raw = raw

    def prove_store(self):
        return SimpleNamespace(graph=BOARD)

    def _bd(self, *args):
        self.calls.append(args)
        if args[:2] == ("show", ITEM):
            return subprocess.CompletedProcess(args, 0, json.dumps([self.raw]), "")
        if args[:2] in (("comments", ITEM), ("comments", "list")):
            return subprocess.CompletedProcess(args, 0, json.dumps(self.raw["comments"]), "")
        raise AssertionError(f"unexpected sd call {args}")


@pytest.fixture
def no_query(monkeypatch):
    queries = []

    def query(proof, text, timeout, **kw):
        queries.append(text)
        raise AssertionError("a complete snapshot must answer without a query")
    monkeypatch.setattr(seeds_plate, "_query", query)
    return queries


def test_show_with_comments_parses_exactly_like_get():
    tracker = Tracker(_row(COMMENTS))
    item, raw = tracker.show_with_comments(ITEM)
    assert tracker.calls == [("show", ITEM, "--json", "--all-comments")]
    assert item == tracker.get(ITEM)
    assert raw["comments"] == COMMENTS


def test_snapshot_comments_project_like_the_graph_query(no_query):
    raw = _row(COMMENTS)
    current = context.current_comments(Tracker(raw), ITEM, snapshot=raw)
    assert current["state"] == "PARTIAL" and current["graph"] == BOARD
    assert [r["position"] for r in current["rows"]] == [5, 4, 3]
    assert current["rows"][1] == {"position": 4, "when": "2026-12-16T15:04:00Z",
                                  "author": seeds_plate.SEEDS + "principal/lead",
                                  "gist": "newest ruling"}
    assert len(current["rows"][2]["gist"]) == work_context.GIST

    lead = context.lead_comments(Tracker(raw), ITEM, ["lead", "admin"], snapshot=raw)
    assert [r["position"] for r in lead["rows"]] == [4, 3, 1]
    assert lead["rows"][0]["text"] == "newest ruling" and not lead["rows"][0]["text_truncated"]
    assert len(lead["rows"][1]["text"].encode()) == context.LEAD_COMMENT_BYTES
    assert lead["rows"][1]["text_truncated"]
    assert no_query == []


@pytest.mark.parametrize("raw", [
    _row(COMMENTS[-2:], comments_total=5),            # capped family
    _row(COMMENTS, comments_folded=2),                 # folded family
    _row(COMMENTS, comments_omitted=3),
    _row([dict(COMMENTS[0], id="1")]),                 # malformed position
    _row([COMMENTS[0], COMMENTS[0]]),                 # duplicate hides a missing comment
    _row([dict(COMMENTS[0], issue_id="another-item")]),
    _row(COMMENTS, id="another-item"),                 # a different item's row
    None,
])
def test_an_incomplete_snapshot_is_never_read_as_the_whole_family(monkeypatch, raw):
    queries = []

    def query(proof, text, timeout, **kw):
        queries.append(text)
        return {"rows": [{"position": 9, "author": "lead", "text": "from the board"}],
                "truncated": False}
    monkeypatch.setattr(seeds_plate, "_query", query)
    tracker = SimpleNamespace(prove_store=lambda: SimpleNamespace(graph=BOARD))
    assert context.complete_comments(raw) is None or raw["id"] != ITEM
    context.current_comments(tracker, ITEM, snapshot=raw)
    lead = context.lead_comments(tracker, ITEM, ["lead"], snapshot=raw)
    assert len(queries) == 2
    assert lead["rows"][0]["text"] == "from the board"


def test_grant_reuses_the_launch_row_instead_of_two_more_reads(tmp_path):
    raw = _row(COMMENTS, labels=["grant:lifegraph"])
    tracker = Tracker(raw)
    shown = tracker.show_with_comments(ITEM)
    tracker.calls.clear()
    seed = grants.read_seed(tracker, ITEM, shown=shown)
    assert tracker.calls == []
    assert seed["metadata"] == {"pinned": "yes"} and seed["parent"] == "fixture-1"
    # The pre-change read path yields the same seed from two separate reads.
    assert grants.read_seed(tracker, ITEM) == seed
    assert len(tracker.calls) == 2

    # A parent is still read (grant inheritance); the item itself is not.
    tracker = Tracker(_row(COMMENTS, labels=["grant:lifegraph"], dependencies=[]))
    shown = tracker.show_with_comments(ITEM)
    tracker.calls.clear()
    rec = {"item": ITEM, "name": "eph-task-abc123", "deadline": None}
    grants.bind_job(tmp_path, rec, shown[0], tracker=tracker, persist=False, shown=shown)
    assert tracker.calls == []


def test_a_row_for_another_item_does_not_stand_in_for_the_grant_read():
    tracker = Tracker(_row(COMMENTS))
    other = (SimpleNamespace(id="another-item"), _row(COMMENTS, id="another-item"))
    grants.read_seed(tracker, ITEM, shown=other)
    assert len(tracker.calls) == 2


def test_spawn_launch_reads_its_item_once(monkeypatch, no_query):
    from shantytown import cli
    raw = _row(COMMENTS, dependencies=[])
    tracker = Tracker(raw)
    monkeypatch.setattr(cli, "_tracker", lambda a, default="files": tracker)
    a = SimpleNamespace(root="/nonexistent")
    assert "one launch read" in cli._spawn_item_context(a, ITEM)
    shown = a._spawn_item_shown
    context.current_comments(lambda: cli._spawn_reader(a), ITEM, snapshot=shown[1])
    context.lead_comments(lambda: cli._spawn_reader(a), ITEM, ["lead"], snapshot=shown[1])
    rec = {"item": ITEM, "name": "eph-task-abc123", "deadline": None}
    grants.bind_job("/nonexistent", rec, a._spawn_item_snapshot, tracker=cli._spawn_reader(a),
                    persist=False, shown=shown)
    assert tracker.calls == [("show", ITEM, "--json", "--all-comments")]
    assert a._spawn_item_snapshot.assignee == "lead"


def test_spawn_item_context_refuses_a_path_shaped_id_before_reading(monkeypatch):
    from shantytown import cli
    tracker = Tracker(_row(COMMENTS))
    monkeypatch.setattr(cli, "_tracker", lambda a, default="files": tracker)
    a = SimpleNamespace(root="/nonexistent")
    assert cli._spawn_item_context(a, "../etc") == ""
    assert tracker.calls == [] and a._spawn_item_shown is None


def test_presence_read_binds_each_subject_and_chunks(monkeypatch):
    from shantytown import seeds_item
    queries = []

    def query(proof, text, timeout, **kw):
        queries.append(text)
        present = seeds_plate.SEEDS + "item/fixture-a1"
        return {"rows": [{"item": {"type": "literal", "value": present}}] if present in text else [],
                "truncated": False}
    monkeypatch.setattr(seeds_item, "_query", query)
    ids = ["fixture-a1"] + [f"fixture-t{i:03d}" for i in range(seeds_item.PRESENCE_CHUNK)]
    assert seeds_item.present_items(Tracker(_row([])), ids) == {"fixture-a1"}
    assert len(queries) == 2
    # Bound subjects, as the exact read uses: a VALUES-bound subject scanned
    # the graph (6.6 s of store time against 0.02 s, measured live).
    assert "VALUES" not in queries[0] and "<" + seeds_plate.SEEDS + "item/fixture-a1> ?p" in queries[0]
    assert BOARD + "#seeds-ephemeral" in queries[0]


@pytest.mark.parametrize("rows", [[{"item": "https://elsewhere.invalid/x"}], [{"other": 1}], ["x"]])
def test_presence_read_refuses_rows_it_did_not_ask_for(monkeypatch, rows):
    from shantytown import seeds_item
    monkeypatch.setattr(seeds_item, "_query", lambda *a, **k: {"rows": rows, "truncated": False})
    with pytest.raises(ValueError):
        seeds_item.present_items(Tracker(_row([])), ["fixture-a1"])


def test_presence_read_refuses_a_truncated_answer(monkeypatch):
    from shantytown import seeds_item
    monkeypatch.setattr(seeds_item, "_query", lambda *a, **k: {"rows": [], "truncated": True})
    with pytest.raises(ValueError):
        seeds_item.present_items(Tracker(_row([])), ["fixture-a1"])


def test_launch_cannot_infer_snapshot_identity_from_the_request(monkeypatch):
    from shantytown import cli
    raw = _row(COMMENTS)
    del raw["id"]
    monkeypatch.setattr(cli, "_tracker", lambda a: Tracker(raw))
    args = SimpleNamespace()
    assert cli._spawn_item_context(args, ITEM) == ""
    assert args._spawn_item_shown is args._spawn_item_snapshot is None


def test_wrong_typed_columns_cannot_prove_absence(monkeypatch):
    from shantytown import seeds_item, query_terms
    monkeypatch.setenv("ST_SEEDS_TYPED_CELLS", query_terms.FORMAT)
    result = {"columns": ["other"], "rows": [], "truncated": False}
    monkeypatch.setattr(seeds_item, "_query", lambda *a, **k: result)
    with pytest.raises(ValueError, match="presence columns"):
        seeds_item.present_items(Tracker(_row([])), [ITEM])
