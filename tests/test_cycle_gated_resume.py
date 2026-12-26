"""A context cycle must not re-dispatch work a human gate still holds.

The plate reader already projects each item's gate ledger, but resume selection
ignored it: an in_progress checkpoint outranked everything, so a cycle restarted
work whose recheck date was a week away. These cases run the real selector over
an RDF board and count every store query it makes.
"""
import json
from argparse import Namespace
from pathlib import Path
from datetime import datetime, timezone

import pytest
from rdflib import RDF, Dataset, Literal, URIRef

import shantytown.cli as cli
from shantytown import plate_capacity, seeds_plate
from shantytown.ask_visibility import is_ask
from shantytown.dispatch import Dispatcher
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.sd import SdTracker, StoreProof
from shantytown.tmux import NullPanes

G = "https://example.test/project/test"
PROOF = StoreProof("--quipu", None, "https://example.test", "test", G)
NOW = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
FUTURE, DUE = "2030-01-08T00:00:00Z", "2030-01-01T11:59:59Z"


def ledger(*rechecks, **changes):
    value = dict(version=1, blockers={}, managed_status=False, generation=0, events=[],
                 gates=[dict(who="reviewer", reason="confirm the result", actor="worker",
                             created_at="2029-12-31T00:00:00Z", recheck_at=at)
                        for at in rechecks])
    return json.dumps(value | changes)


class Board:
    """One synthetic board, served to the reader as RDF and to dispatch as files."""

    def __init__(self, root, monkeypatch):
        self.root, self.data, self.queries = root, Dataset(), []
        (root / "crew").mkdir()
        (root / "items").mkdir()
        (root / "crew/worker.json").write_text(json.dumps(
            {"role": "worker", "pane": "private-worker"}))
        self.panes = NullPanes(screen="❯ ")
        registry, files = FilesRegistry(root / "crew"), FilesTracker(root / "items")
        self.card = registry.get("worker")
        tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
        monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
        monkeypatch.setattr(tracker, "_use_remote_projection", lambda: True)
        monkeypatch.setattr(tracker, "directive_rows", lambda rows: rows)
        monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("per-item read escaped"))
        monkeypatch.setattr(seeds_plate, "_query", self.query)
        monkeypatch.setattr(plate_capacity, "_utcnow", lambda: NOW)
        monkeypatch.setattr(cli, "_tracker", lambda a: tracker)
        monkeypatch.setattr(cli, "_wire", lambda a: Dispatcher(registry, files, self.panes))
        monkeypatch.setattr(cli, "_dispatch_gate", lambda a: None)
        self.tracker = tracker

    def query(self, proof, query, timeout, **kw):
        self.queries.append(query)
        rows = [{str(k): v.toPython() for k, v in row.asdict().items()}
                for row in self.data.query(query)]
        return {"rows": rows, "count": len(rows), "truncated": False}

    def item(self, name, status="open", gates=None, priority=2, blocked_on=None, owner="worker",
             **fields):
        graph, subject = self.data.graph(URIRef(G)), URIRef(seeds_plate.SEEDS + "item/" + name)
        graph.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + "Action")))
        predicates = {key: iri for iri, key in seeds_plate.FIELDS.items()}
        values = dict(id=name, title="work " + name, status=status, assignee=owner,
                      priority=priority, issue_type="task", created_at="2029-12-01T00:00:00Z")
        values.update(fields)
        if gates is not None:
            values["external_blocker_state"] = gates
        for key, value in values.items():
            graph.add((subject, URIRef(predicates[key]), Literal(value)))
        if blocked_on:
            graph.add((subject, URIRef(seeds_plate.BLOCKED_ON[0]),
                       URIRef(seeds_plate.SEEDS + "item/" + blocked_on)))
        (self.root / "items" / f"{name}.json").write_text(json.dumps(
            dict(title="work " + name, status=status, assignee=owner, priority=priority, **fields)))

    def needs_you(self):
        """Project open Asks directly from the fixture, outside the worker plate."""
        graph = self.data.graph(URIRef(G))
        visible = {}
        for subject in graph.subjects(RDF.type, URIRef(seeds_plate.SCHEMA + "Action")):
            row = {seeds_plate.FIELDS[str(key)]: value.toPython()
                   for key, value in graph.predicate_objects(subject)
                   if str(key) in seeds_plate.FIELDS}
            if is_ask(row) and row["status"] == "open" and not row.get("defer_until"):
                visible[row["id"]] = (row["revision"], row.get("defer_until"))
        return visible

    def brief(self):
        args = Namespace(root=self.root, checkpoint_bead="test-held", quipu_node=["example"])
        path = cli._write_resume_brief(args, self.card, "worker", "half way through")
        return json.loads(Path(path).read_text())["text"]

    def state(self, name):
        subject = URIRef(seeds_plate.SEEDS + "item/" + name)
        return (sorted(map(str, self.data.quads((subject, None, None, None)))),
                (self.root / "items" / f"{name}.json").read_bytes())

    def cycle(self, checkpoint="test-held"):
        """The one prompt this cycle submitted, and the reads it cost."""
        self.queries.clear()
        cli._redispatch_after_cycle(Namespace(root=self.root), "worker", checkpoint,
                                    self.card, self.panes)
        assert len(self.panes.sent) == 1
        return self.panes.sent[0][1], len(self.queries)


@pytest.fixture
def board(tmp_path, monkeypatch):
    return Board(tmp_path, monkeypatch)


def dispatched(text):
    return text.split("Work is on your hook: ")[1].split(" ")[0] if "on your hook" in text else None


def test_future_gated_checkpoint_yields_to_eligible_work(board):
    board.item("test-held", "in_progress", ledger(FUTURE), priority=0)
    board.item("test-next")
    board.item("test-ask", issue_type="ask", revision=7, priority=0)
    ask_before = board.state("test-ask")
    assert board.needs_you() == {"test-ask": (7, None)}
    before = board.state("test-held")
    text, _ = board.cycle()
    assert dispatched(text) == "test-next"
    # The held item keeps its checkpoint pointer and says why it is not resumed.
    assert "checkpoint: test-held" in text
    assert "test-held stays open" in text and FUTURE in text
    assert board.state("test-held") == before
    assert board.needs_you() == {"test-ask": (7, None)}
    assert board.state("test-ask") == ask_before


def test_ungated_checkpoint_resumes_as_before(board):
    board.item("test-held", "in_progress")
    board.item("test-next", priority=0)
    text, _ = board.cycle()
    assert dispatched(text) == "test-held" and "HELD" not in text


@pytest.mark.parametrize("gates", [ledger(DUE), ledger(NOW.isoformat()), ledger()])
def test_due_gate_resumes_the_checkpoint(board, gates):
    board.item("test-held", "in_progress", gates)
    board.item("test-next", priority=0)
    text, _ = board.cycle()
    assert dispatched(text) == "test-held" and "HELD" not in text


def test_one_future_gate_among_lapsed_ones_still_holds(board):
    board.item("test-held", "in_progress", ledger(DUE, FUTURE))
    board.item("test-next")
    assert dispatched(board.cycle()[0]) == "test-next"


@pytest.mark.parametrize("gates", [
    "not-json", ledger("soon"), ledger("2030-01-08T00:00:00"), ledger(version=2),
    ledger(gates=[{"who": "reviewer", "recheck_at": FUTURE}]),
    ledger(gates="missing")])
def test_incomplete_gate_state_is_unknown_not_free_and_not_held(board, capsys, gates):
    board.item("test-held", "in_progress", gates)
    board.item("test-next")
    text, _ = board.cycle()
    # Neither the checkpoint nor its replacement is dispatched on a guess.
    assert dispatched(text) is None
    assert "test-held gate state UNKNOWN" in text and "stays open" not in text
    assert "Checkpoint pointer: test-held" in text
    assert "plate UNKNOWN" in capsys.readouterr().err


def test_unknown_gate_on_a_losing_item_does_not_stop_the_winner(board):
    board.item("test-held", "in_progress", priority=0)
    board.item("test-odd", "in_progress", "not-json", priority=3)
    assert dispatched(board.cycle()[0]) == "test-held"


def test_only_gated_work_submits_a_status_prompt_not_a_dispatch(board):
    board.item("test-held", "in_progress", ledger(FUTURE))
    board.item("test-later", gates=ledger(FUTURE))
    before = board.state("test-held")
    text, _ = board.cycle()
    assert dispatched(text) is None
    assert "Checkpoint pointer: test-held" in text and "test-held stays open" in text
    assert board.state("test-held") == before


def test_skipping_held_work_keeps_dependency_readiness(board):
    """The replacement must be runnable, not merely the best-ranked open item."""
    board.item("test-held", "in_progress", ledger(FUTURE))
    board.item("test-foreign", "in_progress", owner="other")
    board.item("test-done", "closed", owner="other")
    board.item("test-stuck", priority=0, blocked_on="test-foreign")
    board.item("test-next", priority=1, blocked_on="test-done")
    assert dispatched(board.cycle()[0]) == "test-next"


def test_an_unready_replacement_is_not_dispatched_in_place_of_held_work(board):
    iri = "https://example.test/external"
    waiting = dict(iri=iri, graph=None, ask="ASK {}", condition="ask", state="waiting",
                   observed_at=None, actor="owner", created_at="2029-12-01T00:00:00Z")
    board.item("test-held", "in_progress", ledger(FUTURE))
    board.item("test-stuck", gates=ledger(blockers={iri: waiting}))
    text, _ = board.cycle()
    assert dispatched(text) is None and "test-held stays open" in text


@pytest.mark.parametrize("queued", [1, 12])
def test_gated_and_ungated_cycles_cost_the_same_single_read(tmp_path, monkeypatch, queued):
    counts, reads = {}, []
    real = seeds_plate.owner_rows
    monkeypatch.setattr(seeds_plate, "owner_rows",
                        lambda *a, **kw: reads.append(a) or real(*a, **kw))
    for name, gates in (("ungated", None), ("gated", ledger(FUTURE))):
        (tmp_path / name).mkdir()
        with monkeypatch.context() as patch:
            board = Board(tmp_path / name, patch)
            board.item("test-held", "in_progress", gates)
            for number in range(queued):
                board.item(f"test-next-{number}")
                board.item(f"test-gated-{number}", "in_progress", gates)
            reads.clear()
            counts[name] = (len(reads), board.cycle()[1], len(reads))
    # One owner read: its candidate query plus its field query, nothing per item.
    assert counts == {"ungated": (0, 2, 1), "gated": (0, 2, 1)}


def test_unknown_winner_survives_both_five_item_limits(board):
    for number in range(5):
        board.item(f"test-other-{number}", "in_progress", ledger(FUTURE))
    board.item("test-held", "in_progress", "not-json")
    brief = board.brief()
    assert len(board.queries) == 2
    prompt, queries = board.cycle()
    assert queries == 2 and dispatched(prompt) is None
    for text in (brief, prompt):
        assert "test-held gate state UNKNOWN" in text
        assert text.count("stays open") == 4


@pytest.mark.parametrize("read_fails", [False, True])
def test_brief_choice_is_provisional_until_dispatch(board, monkeypatch, read_fails):
    board.item("test-held", "in_progress", ledger(FUTURE))
    board.item("test-next")
    text = board.brief()
    assert "chosen: test-next, not started yet" in text
    assert "re-dispatched" not in text and "is not resumed" not in text
    assert "checkpoint item: test-held" in text and "test-held stays open" in text
    assert len(board.queries) == 2

    monkeypatch.setattr(plate_capacity, "_utcnow", lambda: datetime.fromisoformat(FUTURE))
    if read_fails:
        def unavailable(*args, **kwargs):
            raise RuntimeError("plate unavailable")
        monkeypatch.setattr(board.tracker, "plate_rows", unavailable)
    prompt, queries = board.cycle()
    if read_fails:
        assert dispatched(prompt) is None and "UNKNOWN" in prompt
    else:
        assert dispatched(prompt) == "test-held" and queries == 2


@pytest.mark.parametrize("edge,ready", [(None, True), ("https://example.test/undeclared", False)])
def test_resume_readiness_agrees_with_the_readiness_query(board, edge, ready):
    # The separate query reads the wall clock, so this gate is due under both.
    board.item("test-next", gates=ledger("2020-01-01T00:00:00Z"))
    if edge:
        board.data.graph(URIRef(G)).add((
            URIRef(seeds_plate.SEEDS + "item/test-next"),
            URIRef(seeds_plate.SEEDS + "ontology/externalBlockedOn"), URIRef(edge)))
    row, = board.tracker.plate_rows("worker", readiness=True).exact()
    assert row["ready"] is ready
    separate = seeds_plate.unblocked_ids(PROOF, [dict(row, status="open")])
    assert (row["id"] in separate) is ready


def test_readiness_evidence_binds_its_own_subjects(board):
    """An arm without its own VALUES joins the whole board before the subjects."""
    board.item("test-next")
    board.cycle("")
    fields_query, = [q for q in board.queries if "openBlocker" in q]
    for predicate in seeds_plate.readiness_evidence():
        arm = fields_query.split(f'BIND("{predicate}" AS ?predicate)')[0].rsplit("GRAPH ", 1)[1]
        assert "VALUES ?s { " in arm and arm.count("UNION") <= len(seeds_plate.blocked_on())
