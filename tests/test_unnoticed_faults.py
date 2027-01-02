"""Faults that could be put into the program without any test noticing.

A review changed the program one line at a time and ran the tests. Each test here
fails with one of those changes and passes without it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import rdflib

from shantytown import gate_verdict as gv
from shantytown import runtime, seeds_plate
from shantytown.sd import SdTracker, StoreProof

ROOT = Path(__file__).resolve().parents[1]

# rdflib opens its store, parser and query files at first use. Inside a test the host
# guard of conftest.py refuses that when the package cache is below a worktree folder.
rdflib.Dataset().parse(data="", format="turtle").query("ASK {}")

# --- a verdict read returns the records of one pull request and one commit ------

HEAD, OLDER = "a" * 40, "b" * 40
NODE, OTHER_NODE = "PR_kwDOExample42", "PR_kwDOExample43"
VERDICTS = "urn:example:graph:gate-approvals"


def _record(**changes):
    fields = dict(repo="o/n", pr=5, pr_node=NODE, head=HEAD, outcome="approve", by="reviewer",
                  recorded_at="2026-10-28T08:00:00Z", author_agent="author")
    return gv.GateApproval(**fields | changes)


@pytest.fixture
def verdicts():
    """One wanted approval, one for another pull request, one for an older commit."""
    data = rdflib.Dataset()
    records = dict(wanted=_record(), other_pr=_record(pr=6, pr_node=OTHER_NODE),
                   older_commit=_record(head=OLDER))
    for record in records.values():
        data.graph(rdflib.URIRef(VERDICTS)).parse(data=record.turtle(), format="turtle")

    def read(query, column):
        return sorted(str(row[column]) for row in data.query(query))
    return records, read


# approval() also recomputes each record's name from the pull request and commit it
# was asked about, so a read without a filter approves nothing by itself. That second
# check hid the missing filter from every test that looks only at the approval.

def test_the_verdict_read_leaves_out_another_pull_request(verdicts):
    records, read = verdicts
    found = read(gv.gates_query(gv.pr_iri(NODE), HEAD, VERDICTS), "gate")
    assert records["other_pr"].iri not in found
    assert records["wanted"].iri in found


def test_the_verdict_read_leaves_out_another_commit(verdicts):
    records, read = verdicts
    found = read(gv.gates_query(gv.pr_iri(NODE), HEAD, VERDICTS), "gate")
    assert records["older_commit"].iri not in found
    assert records["wanted"].iri in found


def test_the_verdict_history_lists_the_commits_of_one_pull_request(verdicts):
    _, read = verdicts
    assert read(gv.heads_query(gv.pr_iri(NODE), VERDICTS), "head") == [HEAD, OLDER]
    assert read(gv.heads_query(gv.pr_iri(OTHER_NODE), VERDICTS), "head") == [HEAD]


# --- a deleted blocker holds nothing --------------------------------------------

BOARD = "https://example.test/project/test"
PROOF = StoreProof("--quipu", None, "https://example.test", "test", BOARD)


@pytest.fixture
def board(monkeypatch):
    """Three open items: one blocker deleted, one closed, one still open."""
    data = rdflib.Dataset()
    graph, iri = data.graph(rdflib.URIRef(BOARD)), rdflib.URIRef
    predicates = {key: name for name, key in seeds_plate.FIELDS.items()}

    def item(name, status, owner):
        subject = iri(seeds_plate.SEEDS + "item/" + name)
        graph.add((subject, rdflib.RDF.type, iri(seeds_plate.SCHEMA + "Action")))
        for key, value in dict(id=name, title="work " + name, status=status, assignee=owner,
                               priority=2, issue_type="task",
                               created_at="2029-12-01T00:00:00Z").items():
            graph.add((subject, iri(predicates[key]), rdflib.Literal(value)))
        return subject

    for state in ("tombstone", "closed", "open"):
        graph.add((item("test-behind-" + state, "open", "worker"), iri(seeds_plate.BLOCKED_ON[0]),
                   item("test-blocker-" + state, state, "someone-else")))

    def query(proof, text, timeout, **kw):
        rows = [{str(key): value.toPython() for key, value in row.asdict().items()}
                for row in data.query(text)]
        return {"rows": rows, "count": len(rows), "truncated": False}
    monkeypatch.setattr(seeds_plate, "_query", query)


def test_a_deleted_blocker_does_not_hold_an_item_on_the_plate(board, monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(tracker, "_use_remote_projection", lambda: True)
    monkeypatch.setattr(tracker, "directive_rows", lambda rows: rows)
    rows = tracker.plate_rows("worker", readiness=True).exact()
    assert {row["id"]: row["ready"] for row in rows} == {
        "test-behind-tombstone": True, "test-behind-closed": True, "test-behind-open": False}


def test_a_deleted_blocker_does_not_lower_the_ready_count(board):
    # Ready: the two items behind a finished blocker, and the open blocker itself.
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert seeds_plate.ready_count(PROOF, now=now) == 3


# --- an interpreter that cannot import the package is refused -------------------

def test_an_interpreter_without_the_package_is_not_usable(tmp_path):
    """Two real interpreters that differ only in whether they find the package. The
    other tests replace this check, or ask it about the interpreter that runs them,
    which has the package: an answer that is always yes passed them all."""
    def interpreter(name, setup):
        path = tmp_path / name
        path.write_text(f'#!/bin/sh\n{setup}\nexec "{sys.executable}" -S "$@"\n')
        path.chmod(0o755)
        return str(path)
    assert runtime._usable(interpreter("with", f'export PYTHONPATH="{ROOT}"')) is True
    assert runtime._usable(interpreter("without", "unset PYTHONPATH")) is False


# --- the scrub guard's self-test ends at a failed bare init ---------------------

@pytest.mark.timeout(400)       # as the other self-test probes: up to 90 s under load
def test_the_scrub_selftest_ends_at_a_failed_bare_init(tmp_path):
    """git reports a failure but leaves a working repository behind. With nothing
    there, the next command fails and hides that this failure was not checked."""
    bins, work, seen = tmp_path / "bin", tmp_path / "work", tmp_path / "seen"
    bins.mkdir()
    work.mkdir()
    (bins / "git").write_text(f'''#!/bin/sh
case " $* " in
  *" init "*" --bare "*)
    "{shutil.which("git")}" "$@" || exit 1
    [ -e "{seen}" ] && exit 0
    echo "$*" > "{seen}"
    exit 1 ;;
esac
exec "{shutil.which("git")}" "$@"
''')
    (bins / "git").chmod(0o755)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "pre-push-scrub-guard.sh"), "--selftest"], cwd=work,
        env={**os.environ, "PATH": f"{bins}{os.pathsep}{os.environ['PATH']}",
             "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
             "SCRUB_PATTERNS_FILE": str(tmp_path / "absent")},
        capture_output=True, text=True, timeout=90)
    assert seen.exists(), result.stdout + result.stderr
    assert result.returncode != 0, result.stdout + result.stderr
