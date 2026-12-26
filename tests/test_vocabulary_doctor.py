"""The doctor leg that catches blocker edges no reader honours.

Without an alias, an earlier blockedOn spelling reads as "no blocker", so a
blocked item is counted ready. These tests show the leg saying no in that state,
against a real SPARQL store, and show the ready count it protects going wrong.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shantytown import governor_metrics, vocabulary_metrics
from shantytown import cli, config, operator_policy, seeds_plate, vocabulary_doctor

_REAL_LOAD = operator_policy._load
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
        monkeypatch.setattr(vocabulary_doctor, "check", lambda prove, root=None, leg=leg: (leg, "BLOCKER LEG"))
        monkeypatch.setattr(vocabulary_doctor, "check_naming",
                            lambda prove, root=None, leg=leg: (leg, "NAMING LEG"))
        assert cli._doctor_blocker_vocabulary("/nonexistent", before) == after
    out = capsys.readouterr().out
    assert "BLOCKER LEG" in out and "NAMING LEG" in out


def test_doctor_reads_aliases_from_the_callers_root(monkeypatch, tmp_path):
    from shantytown import operator_policy as op
    real = op._load
    seen = []
    monkeypatch.setattr(op, "_load", lambda root=None: seen.append(root) or real(root))
    monkeypatch.setattr(vocabulary_doctor, "tracker_proof", lambda root: PROOF)
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: {"rows": []})
    cli._doctor_blocker_vocabulary(tmp_path, 0)
    assert seen and all(root == tmp_path for root in seen)


# --- stored operator naming ---------------------------------------------------

def _naming_store(monkeypatch, *, labels=(), title=None, notes=None, blocker=False):
    """One item carrying the given labels, title and notes, in a real store."""
    rdflib = pytest.importorskip("rdflib")
    dataset = rdflib.Dataset()
    graph = dataset.graph(rdflib.URIRef(G + "#seeds-ephemeral"))
    schema = rdflib.Namespace(seeds_plate.SCHEMA)
    item = rdflib.URIRef(seeds_plate.SEEDS + "item/one")
    graph.add((item, schema.name, rdflib.Literal(title or "ordinary work")))
    if blocker:
        dataset.graph(rdflib.URIRef(G)).add((item, rdflib.URIRef(OLD + "blockedOn"), item))
    for label in labels:
        graph.add((item, schema.keywords, rdflib.Literal(label)))
    if notes:
        graph.add((item, rdflib.URIRef(seeds_plate.SEEDS + "ontology/notes"), rdflib.Literal(notes)))

    def query(proof, text, timeout):
        rows = [{str(k): str(v) for k, v in row.asdict().items()} for row in dataset.query(text)]
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, "_query", query)


def _named(monkeypatch, **fields):
    policy = config.OperatorPolicy(**fields)
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)


# One red case per kind: an upgrade that leaves [operator] unset (the neutral
# "operator") while stored items still use the earlier handle.
@pytest.mark.parametrize("store,shown", [
    (dict(labels=["needs-avery"]), "label needs-avery"),
    (dict(labels=["blocked:needs-avery"]), "label blocked:needs-avery"),
    (dict(labels=["needs-avery-decision"]), "label needs-avery-decision"),
    (dict(labels=["decision-avery"]), "label decision-avery"),
    (dict(labels=["avery-directive"]), "label avery-directive"),
    (dict(title="ASK Avery: pick a date"), 'title "ASK avery"'),
    (dict(title="ASK avery no colon"), 'title "ASK avery"'),
    (dict(notes="context\navery_quote: do it\navery_source: chat"), "note field avery_quote"),
])
def test_unset_operator_with_old_stored_naming_is_red(monkeypatch, store, shown):
    _naming_store(monkeypatch, **store)
    _named(monkeypatch)
    code, text = vocabulary_doctor.check_naming(lambda: PROOF)
    assert code == vocabulary_doctor.ACTIONABLE, text
    assert shown in text and "[operator] name" in text


def test_a_different_configured_handle_is_red_too(monkeypatch):
    _naming_store(monkeypatch, labels=["needs-avery"], notes="avery_quote: x")
    _named(monkeypatch, name="blair")
    code, text = vocabulary_doctor.check_naming(lambda: PROOF)
    assert code == vocabulary_doctor.ACTIONABLE
    assert "label needs-avery" in text and "note field avery_quote" in text


def test_matching_configuration_is_green(monkeypatch):
    _naming_store(monkeypatch, labels=["needs-avery", "decision-avery", "avery-directive",
                                       "needs-avery-decision", "decision-needed", "needs-authority"],
                  title="ASK avery: pick", notes="av_quote: do it")
    _named(monkeypatch, name="avery", notes_prefix="av")
    code, text = vocabulary_doctor.check_naming(lambda: PROOF)
    assert code == vocabulary_doctor.OK, text


def test_ignored_handles_are_not_reported(monkeypatch):
    _naming_store(monkeypatch, labels=["needs-review"], title="ASK sattler: which lane")
    _named(monkeypatch, ignore_handles=("review", "sattler"))
    assert vocabulary_doctor.check_naming(lambda: PROOF)[0] == vocabulary_doctor.OK


def test_naming_leg_cannot_tell_on_unreadable_policy_store_or_rows(monkeypatch):
    def broken(root=None):
        raise operator_policy.Unreadable("operator policy UNKNOWN: test")
    monkeypatch.setattr(operator_policy, "current", broken)
    assert vocabulary_doctor.check_naming(lambda: PROOF)[0] == vocabulary_doctor.CANNOT_TELL
    _named(monkeypatch)

    def boom(*args):
        raise OSError("down")
    assert vocabulary_doctor.check_naming(boom)[0] == vocabulary_doctor.CANNOT_TELL
    for rows in ([{"value": 7}], [{"value": f"needs-x{i}"} for i in range(257)]):
        monkeypatch.setattr(seeds_plate, "_query", lambda *a, rows=rows: {"rows": rows})
        assert vocabulary_doctor.check_naming(lambda: PROOF)[0] == vocabulary_doctor.CANNOT_TELL
    assert vocabulary_doctor.check_naming(lambda: None)[0] == vocabulary_doctor.OK


def test_daily_vocabulary_is_local_to_each_governor_instance(tmp_path, monkeypatch):
    monkeypatch.setattr(operator_policy, "_load", _REAL_LOAD)
    _naming_store(monkeypatch, labels=["needs-avery"], title="ASK Avery: help",
                  notes="avery_quote: help", blocker=True)
    monkeypatch.setattr(vocabulary_doctor, "tracker_proof", lambda root: PROOF)
    reads = []
    query = seeds_plate._query

    def counted(*args):
        reads.append(1)
        return query(*args)

    monkeypatch.setattr(seeds_plate, "_query", counted)
    sent = {}
    monkeypatch.setattr(governor_metrics, "_push", lambda url, job, instance, body, **kw:
                        sent.update({(job, instance): body}))
    for host, expected in (("default", 4), ("configured", 0)):
        root = tmp_path / host
        root.mkdir()
        if host == "configured":
            config.config_path(root).write_text(
                f'[operator]\nname = "avery"\nvocabulary_aliases = ["{OLD}"]\n')
        vocabulary_metrics.refresh(root, now=100)
        vocabulary_metrics.refresh(root, now=101)
        assert governor_metrics.publish(root, [], now=102, instance=host,
                                        url="http://gw.invalid") == governor_metrics.OK
        body = sent[governor_metrics.JOB, host]
        assert f"st_unread_stored_spellings {expected}" in body.splitlines()
        assert "[operator]" in body
    assert len(reads) == 2


def test_failed_daily_read_drops_old_zero_and_does_not_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(vocabulary_doctor, "tracker_proof", lambda root: PROOF)
    reads = []

    def query(*args):
        reads.append(1)
        if len(reads) > 1:
            raise TimeoutError
        return dict(rows=[], count=0, truncated=False)

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert vocabulary_metrics.metrics(tmp_path, 0) == ""
    vocabulary_metrics.refresh(tmp_path, now=0)
    assert "st_unread_stored_spellings 0" in vocabulary_metrics.metrics(tmp_path, 1)
    day = vocabulary_metrics.DAY
    assert vocabulary_metrics.metrics(tmp_path, day) == ""
    with pytest.raises(TimeoutError):
        vocabulary_metrics.refresh(tmp_path, now=day)
    vocabulary_metrics.refresh(tmp_path, now=day + 60)
    assert vocabulary_metrics.metrics(tmp_path, day + 60) == ""
    assert len(reads) == 2
