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
from test_ephemeral import store  # noqa: F401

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
        if args[:3] == ("update", ITEM, "--status=in_progress"):
            return subprocess.CompletedProcess(args, 0, "[]", "")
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
    _row([dict(COMMENTS[0], issue_id="another-item")]),
    _row(COMMENTS, id="another-item"),                 # a different item's row
    _row([COMMENTS[0], COMMENTS[1], COMMENTS[1]]),     # duplicate position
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


def test_folded_task_context_filters_before_limits(monkeypatch):
    import rdflib as rdf

    dataset = rdf.Dataset()
    graph = dataset.graph(rdf.URIRef(BOARD))
    schema = rdf.Namespace(work_context.SCHEMA)
    principal = seeds_plate.SEEDS + "principal/"
    for pos, author, body in [
        (199, "admin", "checkpoint"), (210, "lead", "Context: stale"),
        (212, "lead", "Context — " + "é" * 3000), (213, "lead", "progress"),
        (214, "lead", "progress"), (215, "lead", "progress"), (216, "other", "Context: fake"),
        (217, None, "Context: forged literal"),
    ]:
        node = rdf.BNode()
        graph.add((node, schema.parentItem, rdf.URIRef(seeds_plate.SEEDS + "item/" + ITEM)))
        graph.add((node, schema.author, rdf.URIRef(principal + author) if author
                   else rdf.Literal(principal + "lead")))
        graph.add((node, schema.position, rdf.Literal(pos)))
        graph.add((node, schema.text, rdf.Literal(body)))
    calls = []

    def query(proof, text, timeout, **kw):
        calls.append(text)
        return {"rows": [{k: str(v) for k, v in row.asdict().items()} for row in dataset.query(text)]}

    monkeypatch.setattr(seeds_plate, "_query", query)
    raw = _row([_comment(210, "lead", "Context: stale")], comments_folded=1)
    result = context.lead_comments(Tracker(raw), ITEM, ["lead", "admin"], snapshot=raw,
                                   dispatcher="lead", administrator="admin")
    assert len(calls) == 1
    assert [row["position"] for row in result["rows"]] == ["215", "212", "199"]
    current = result["rows"][1]
    assert current["text_truncated"] and len(current["text"].encode()) <= 2400


@pytest.mark.parametrize("flags", [{"partial": True}, {"truncated": True}, {"has_more": True}, {}])
def test_task_context_rejects_incomplete_or_foreign_rows(monkeypatch, flags):
    author = seeds_plate.SEEDS + "principal/" + ("lead" if flags else "other/lead")
    response = dict(flags, rows=[{"position": 1, "author": author, "text": "Context: fake"}])
    monkeypatch.setattr(seeds_plate, "_query", lambda *args, **kw: response)
    result = context.lead_comments(Tracker(None), ITEM, ["lead", "admin"],
                                   dispatcher="lead", administrator="admin")
    assert result["state"] == "UNKNOWN" and not result["rows"]


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("case", ["live", "queued", "blocker", "governor", "busy", "merged", "launch"])
def test_spawn_read_budget(store, monkeypatch, capsys, case, preview):
    from shantytown import cli, ephemeral as eph
    from shantytown.spawn_preflight import GovernorExclusion
    from test_ephemeral import _task

    root, panes, launched = store
    # Force both comment readers off the shared row to expose any early queries.
    raw = _row(COMMENTS, comments_folded=1, dependencies=[])
    tracker = Tracker(raw)
    monkeypatch.setattr(cli, "_tracker", lambda a: tracker)
    queries, graphs = [], []

    def query(proof, text, timeout, **kw):
        queries.append(text)
        return {"rows": [], "truncated": False}

    def collect(root, item, nodes):
        graphs.append(item)
        return {"state": "UNKNOWN", "nodes": ["example"]}

    monkeypatch.setattr(seeds_plate, "_query", query)
    monkeypatch.setattr(context, "collect", collect)
    flags = ["--no-pr"]
    if case in ("live", "queued"):
        monkeypatch.setattr(eph, "task_holders", lambda *a, **kw: [case])
    elif case == "blocker":
        raw["dependencies"] = [dict(id="fixture-1", dependency_type="blocks", status="open")]
    elif case == "governor":
        monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda *a: GovernorExclusion("tier"))
    elif case == "busy":
        monkeypatch.setattr(panes, "exists", lambda name: name.startswith("st-eph-task-"))
    elif case == "merged":
        flags = ["--pr", "7"]
        monkeypatch.setattr(cli, "_gh_json", lambda path: dict(number=7, state="closed", merged=True))
    if preview:
        flags.append("-n")
    rc = _task(root, ITEM, *flags)
    out = capsys.readouterr()
    if case == "launch":
        assert rc == cli.OK and len(launched) == int(not preview)
        assert graphs == [ITEM] and len(queries) == 3
        prompt = out.out if preview else cli._spawn_job_prompt(eph.live(root)[0])
        assert "one launch read" in prompt and "example" in prompt
    else:
        assert rc == cli.REFUSED and not launched and not eph.live(root)
        reason = {"live": "task job: live", "queued": "task job: queued",
                  "blocker": "open blocker", "busy": "already exists",
                  "governor": "--despite-governor", "merged": "PR head branch is unproved"}
        assert reason[case] in out.err
        assert not graphs and not queries
    log = eph.ledger_dir(root) / "spawn-attempts.jsonl"
    if preview:
        assert not log.exists()
    else:
        start, end = map(json.loads, log.read_text().splitlines())
        assert start["attempt_id"] == end["attempt_id"]
        assert end["item_reads"] == (0 if case in ("live", "queued") else 1)
        assert end["disposition"] == ("launched" if case == "launch" else "refused")
    # The claim is one write against that same read, never a second read.
    assert [call[0] for call in tracker.calls] == (
        [] if case in ("live", "queued") else
        ["show", "update"] if case == "launch" and not preview else ["show"])


def test_retry_attempt_reads(store, monkeypatch):
    from shantytown import cli, ephemeral as eph
    from test_ephemeral import _st, _task, _two_slots

    root, _, launched = store
    _two_slots(root)
    tracker = Tracker(_row([], dependencies=[]))
    monkeypatch.setattr(cli, "_tracker", lambda a: tracker)
    monkeypatch.setattr(context, "collect", lambda *args: {})
    monkeypatch.setattr(seeds_plate, "_query", lambda *args, **kw: {"rows": []})
    monkeypatch.setattr(eph, "kick_drain", lambda root: None)
    monkeypatch.setattr(cli, "_spawn_result_evidence", lambda a: lambda *args, **kw: "fixture-8")

    def write(item, *, revision, comment, **fields):
        tracker.calls.append(("settle" if comment else "claim", item))
        tracker.raw.update(fields, revision=revision + 1)
        if comment:
            tracker.raw.update(comments=[_comment(1, "lead", comment)], comments_total=1)

    monkeypatch.setattr(tracker, "job_status", write)
    assert _task(root, ITEM, "--no-pr") == cli.OK
    first, = eph.live(root)
    tracker.calls.clear()
    assert _st(root, "--retry", first["name"]) == cli.OK
    assert len(launched) == 2
    calls = [call[0] for call in tracker.calls]
    assert calls == ["show", "show", "comments", "show", "settle", "show", "claim"]
    log = (eph.ledger_dir(root) / "spawn-attempts.jsonl").read_text()
    assert ITEM not in log and "one launch read" not in log
    _, previous, start, end = map(json.loads, log.splitlines())
    assert previous["attempt_id"] != start["attempt_id"] == end["attempt_id"]
    assert end["disposition"] == "launched"
    assert end["item_reads"] == calls.count("show")
