"""The reader on the cases of the query's own contract, through the real query text."""
import json
from pathlib import Path
import re

import pytest
import rdflib

import ask_answer_cases as cases
from shantytown import ask_answer
from sparql_once import ask as query

ROOT = Path(__file__).resolve().parents[1]
DEFINITION = ROOT / "tests/fixtures/signed_answers/ask_signed_answers_v1.json"
DOC = ROOT / "docs/work-context.md"
CREATION = {"actor": "urn:fixture:admin", "timestamp": "2030-01-01T00:00:00Z"}


@pytest.fixture
def cfg(tmp_path):
    ask_answer._PINNED.clear()
    (tmp_path / "query.json").write_text(DEFINITION.read_text())
    table = "{{ {} }}".format
    pairs = lambda d: table(", ".join(f"{k} = {json.dumps(v)}" for k, v in d.items()))
    (tmp_path / "answers.toml").write_text("\n".join([
        'endpoint = "http://graph.test"', 'definition = "query.json"', f'project = "{cases.PROJECT}"',
        f'requests = "{cases.REQUESTS}"', f'answers = "{cases.ANSWERS}"', f'open_status = "{cases.OPEN}"',
        "answers_g = 7", "answers_creation = " + pairs(CREATION), "control = " + pairs(cases.CONTROL),
        "evidence = " + pairs({"attested_only": "fixture:record", "reader_scope": "fixture:scope"}),
        *(f'[[admitted]]\nsigner = "{signer}"\nactor = "{cases.OPERATOR}"' for signer in cases.SIGNERS)]))
    (tmp_path / "shantytown.toml").write_text(
        f'[env]\nSHANTY_SIGNED_ANSWERS = "{tmp_path / "answers.toml"}"\nSHANTY_ONTO_NS = "{cases.A}"\n')
    yield ask_answer.settings(tmp_path)
    ask_answer._PINNED.clear()


def server(quads):
    """A store that runs the stored query itself, so the rows are the query's and not a test's idea of them."""
    store = rdflib.Dataset()
    store.parse(data=cases.nquads(source=quads), format="nquads")
    definition = json.loads(DEFINITION.read_text())

    def http(url, body, timeout):
        if "/graphs?" in url:
            return {"count": 1, "graphs": [{"iri": cases.ANSWERS, "class": "committed", "g": 7,
                                            "creation": dict(CREATION)}]}
        sparql = definition["template"]
        for param in definition["params"]:
            value = body["params"].get(param["name"], param.get("default"))
            sparql = sparql.replace("{" + param["name"] + "}", value)
        rows = [{str(k): v.toPython() if isinstance(v, rdflib.Literal) else str(v)
                 for k, v in row.asdict().items()} for row in query(store, sparql)]
        return {"query": body["name"], "sparql": sparql, "rows": rows, "count": len(rows), "truncated": False}

    return http


def read(cfg, quads, seen):
    """Every Ask in `seen`, in calls that leave a place for the control."""
    http, asks, got = server(quads), list(seen.items()), {}
    for i in range(0, len(asks), 49):
        call = {iri.removeprefix(cases.PREFIX): revision for iri, revision in asks[i:i + 49]}
        got |= ask_answer.read(call, cfg, receipts=False, http=http)
    return {cases.PREFIX + name: answer for name, answer in got.items()}


def test_every_case_of_the_contract_reads_as_it_says(cfg):
    got = read(cfg, cases.quads, {ask: cases.SEEN.get(ask, 3) for ask in cases.want})
    assert {ask: answer.state for ask, answer in got.items()} == {
        ask: state for ask, (state, _) in cases.want.items()}
    assert got[cases.PREFIX + "later"].reason == "later"
    again = got[cases.PREFIX + "asked-again"]
    assert (again.choice.option, [(c.option, c.revision) for c in again.history]) == ("Yes", [("No", 3)])


def listed():
    """The changes that the documentation says st cannot see, with what each reads as."""
    return {(fact, change): state for facts, change, state in
            re.findall(r"^\| ([a-z_, ]+) \| ([a-zA-Z ]+) \| (answered|unanswered) \|", DOC.read_text(), re.M)
            for fact in facts.split(", ")}


def test_every_changed_fact_is_unknown_or_named_in_the_documentation(cfg):
    quads, asks = cases.changed_facts()
    columns = set(re.findall(r"[?](\w+)", json.loads(DEFINITION.read_text())["template"].split("WHERE")[0]))
    assert set(cases.FACTS) | {"ask", "decision"} == columns
    assert len(asks) == 4 * len(cases.FACTS) + 5 + 2
    assert listed() and set(listed()) <= set(asks.values())
    waiting = cases.PREFIX + "waiting"
    got = read(cfg, cases.quads + quads, dict.fromkeys([waiting, *asks], 3))
    assert {asks[ask]: answer.state for ask, answer in got.items() if ask in asks} == (
        dict.fromkeys(asks.values(), ask_answer.UNKNOWN) | listed())
    # A record that now points at another Ask makes that one unknown.
    assert got[waiting].state == ask_answer.UNKNOWN
