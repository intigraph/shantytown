"""The doctor leg that catches blocker edges no reader honours.

Without an alias, an earlier blockedOn spelling reads as "no blocker", so a
blocked item is counted ready. These tests show the leg saying no in that state,
against a real SPARQL store, and show the ready count it protects going wrong.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shantytown import cli, config, operator_policy, seeds_plate, vocabulary_doctor

G = "https://seeds.example/project/demo"
PROOF = SimpleNamespace(graph=G, quipu_url="https://quipu.example")
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OLD = "https://example.test/old#"


def _policy(monkeypatch, *aliases):
    policy = config.OperatorPolicy(vocabulary_aliases=aliases)
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)


def _store(monkeypatch):
    """One open item blocked by open work through the earlier spelling."""
    rdflib = pytest.importorskip("rdflib")
    dataset = rdflib.Dataset()
    graph = dataset.graph(rdflib.URIRef(G))
    schema = rdflib.Namespace(seeds_plate.SCHEMA)
    items = rdflib.Namespace(seeds_plate.SEEDS + "item/")
    status = rdflib.URIRef(seeds_plate.SEEDS + "ontology/status")
    for name in ("blocked", "blocker"):
        graph.add((items[name], rdflib.RDF.type, schema.Action))
        graph.add((items[name], schema.identifier, rdflib.Literal(name)))
        graph.add((items[name], schema.name, rdflib.Literal(name)))
        graph.add((items[name], status, rdflib.Literal("open")))
    graph.add((items["blocked"], rdflib.URIRef(OLD + "blockedOn"), items["blocker"]))

    def query(proof, text, timeout):
        rows = [{str(k): str(v) for k, v in row.asdict().items()} for row in dataset.query(text)]
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, "_query", query)


def test_unconfigured_earlier_spelling_is_red_and_names_the_fix(monkeypatch):
    _store(monkeypatch)
    _policy(monkeypatch)
    # The hazard this leg exists for: the blocked item is counted ready.
    assert seeds_plate.ready_count(PROOF, now=NOW) == 2
    code, text = vocabulary_doctor.check(lambda: PROOF)
    assert code == vocabulary_doctor.ACTIONABLE
    assert OLD + "blockedOn" in text and "vocabulary_aliases" in text


def test_configured_alias_is_green_and_holds_the_blocked_item(monkeypatch):
    _store(monkeypatch)
    _policy(monkeypatch, OLD)
    assert seeds_plate.ready_count(PROOF, now=NOW) == 1
    code, text = vocabulary_doctor.check(lambda: PROOF)
    assert code == vocabulary_doctor.OK and "✓" in text


def test_canonical_only_store_is_green_without_aliases(monkeypatch):
    _policy(monkeypatch)
    canonical = seeds_plate.blocked_on()[0]
    assert vocabulary_doctor.check(lambda: PROOF, read=lambda proof: {canonical})[0] == vocabulary_doctor.OK


def test_unreadable_store_or_vocabulary_cannot_tell(monkeypatch):
    _policy(monkeypatch)

    def boom(*args):
        raise OSError("down")
    assert vocabulary_doctor.check(boom)[0] == vocabulary_doctor.CANNOT_TELL
    assert vocabulary_doctor.check(lambda: PROOF, read=boom)[0] == vocabulary_doctor.CANNOT_TELL


def test_malformed_or_overfull_rows_cannot_tell(monkeypatch):
    _policy(monkeypatch)
    for rows in ([{"predicate": 7}], [{"predicate": f"{OLD}{i}blockedOn"} for i in range(65)]):
        monkeypatch.setattr(seeds_plate, "_query", lambda *a, rows=rows: {"rows": rows})
        assert vocabulary_doctor.check(lambda: PROOF)[0] == vocabulary_doctor.CANNOT_TELL


def test_no_graph_tracker_has_nothing_to_check():
    assert vocabulary_doctor.check(lambda: None)[0] == vocabulary_doctor.OK


def test_doctor_folds_the_leg_into_its_exit(monkeypatch, capsys):
    for leg, before, after in ((vocabulary_doctor.ACTIONABLE, 0, 1), (vocabulary_doctor.OK, 0, 0),
                               (vocabulary_doctor.CANNOT_TELL, 1, 2), (vocabulary_doctor.ACTIONABLE, 2, 2)):
        monkeypatch.setattr(vocabulary_doctor, "check", lambda prove, leg=leg: (leg, "BLOCKER LEG"))
        assert cli._doctor_blocker_vocabulary("/nonexistent", before) == after
    assert "BLOCKER LEG" in capsys.readouterr().out
