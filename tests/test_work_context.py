"""Exact work-item context before semantic search (aegis-ayj).

Replays the bravo retro: a search for the exact ID answered NO CONTEXT while the
item had eight linked episodes. Each section is its own bounded read, so one
failed read is UNKNOWN and never an empty answer.
"""
from types import SimpleNamespace

import pytest

from shantytown import seeds_item, work_context
from shantytown.protocols import WorkItem

ONTO = "http://aegis.gastown.local/ontology/"
GRAPH = "https://seeds.local/project/aegis"


def item(**over):
    base = dict(id="aegis-edp", title="Use DNS names only", status="closed", assignee="arnold",
                priority=0, description="", notes="gated on Gold main green",
                defer_until=None, open_blockers=("aegis-spz",), due_at="2026-11-07T21:43:09Z")
    return WorkItem(**{**base, **over})


class Tracker:
    def __init__(self, proof=None, error=None):
        self.proof, self.error = proof, error

    def prove_store(self):
        if self.error:
            raise self.error
        return self.proof


PROOF = SimpleNamespace(quipu_url="http://quipu.test", graph=GRAPH)
EPISODE = {"act": ONTO + "episode_x", "when": {"datatype": "xsd:dateTime", "value": "2026-10-25T02:25:50Z"},
           "label": "arnold-edp-final-end", "who": "session s arnold task:aegis-edp",
           "gist": "BEFORE: bravo moved\nAFTER: names"}


def answer(rows_for):
    """A fake /query: rows chosen by which section's query it is."""
    seen = []

    def query(proof, sparql, timeout, *, verbose=False):
        seen.append(sparql)
        for key, rows in rows_for.items():
            if key in sparql:
                if isinstance(rows, Exception):
                    raise rows
                return {"rows": rows}
        return {"rows": []}
    return query, seen


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(seeds_item, "read_item", lambda tracker, item_id: item())


def run(monkeypatch, rows_for, tracker=None):
    query, seen = answer(rows_for)
    monkeypatch.setattr(work_context, "_query", query)
    monkeypatch.setattr(work_context, "_root_query", query)
    ctx = work_context.context(tracker or Tracker(PROOF), "aegis-edp", onto=ONTO)
    return ctx, work_context.render(ctx), seen


def test_exact_reads_surface_linked_episodes_a_search_would_miss(monkeypatch, known):
    ctx, text, seen = run(monkeypatch, {
        "aboutWorkItem": [EPISODE],
        "parentItem": [{"position": 31, "when": "2026-10-25T02:25:57Z",
                        "author": "https://seeds.local/principal/arnold", "gist": "END recap"}],
        "trackedBy": [{"ruling": ONTO + "r1", "label": "dns-names-only", "type": ONTO + "Directive"}],
    })
    assert "EXACT CONTEXT for aegis-edp" in text
    assert "[closed] P0 Use DNS names only @arnold" in text
    assert "blocked on: aegis-spz" in text and "notes: gated on Gold main green" in text
    assert "episodes (1):" in text and "2026-10-25T02:25:50Z arnold-edp-final-end: BEFORE: bravo moved AFTER: names" in text
    assert "#31 2026-10-25T02:25:57Z arnold: END recap" in text
    assert "dns-names-only" in text
    assert "record: " + EPISODE["act"] in text
    assert "source: " + EPISODE["who"] in text
    assert "record: " + ONTO + "r1" in text
    assert "exact read:" in text
    assert "is not absence" in text
    # Every read names its subject exactly; none is an unbound scan.
    assert all(f"<{ONTO}aegis-edp>" in q or "<https://seeds.local/item/aegis-edp>" in q for q in seen)
    assert not any("CONTAINS" in q or "REGEX" in q for q in seen)
    assert all("LIMIT" in q for q in seen)


def test_missing_episode_attribution_is_explicit_unknown(monkeypatch, known):
    evidence = {k: v for k, v in EPISODE.items() if k != "who"}
    _, text, _ = run(monkeypatch, {"aboutWorkItem": [evidence]})
    assert "record: " + EPISODE["act"] + "; source: UNKNOWN" in text


def test_one_failed_read_is_unknown_and_the_others_still_answer(monkeypatch, known):
    _, text, _ = run(monkeypatch, {"aboutWorkItem": TimeoutError("timed out"),
                                   "trackedBy": [], "parentItem": []})
    assert "episodes: UNKNOWN (TimeoutError: timed out); this is not an empty answer" in text
    links = f"(<{work_context.QUECHUA}trackedBy>|<{ONTO}trackedBy>)"
    assert f"rulings: 0 found at ?ruling {links} <{ONTO}{item().id}>" in text
    assert "comments: 0 found at https://seeds.local/item/aegis-edp in " + GRAPH in text


def test_an_absent_item_is_named_not_rendered_as_empty(monkeypatch):
    def absent(tracker, item_id):
        raise LookupError("exact native item absent")
    monkeypatch.setattr(seeds_item, "read_item", absent)
    _, text, _ = run(monkeypatch, {})
    assert "item: UNKNOWN (item absent: exact native item absent)" in text


def test_an_unproven_store_makes_every_graph_section_unknown(monkeypatch, known):
    _, text, seen = run(monkeypatch, {}, tracker=Tracker(error=RuntimeError("no seeds where")))
    assert seen == []
    for name in ("comments", "episodes", "rulings"):
        assert f"{name}: UNKNOWN (store unproven: RuntimeError: no seeds where)" in text


def test_a_malformed_id_is_refused_before_any_read(monkeypatch):
    with pytest.raises(ValueError):
        work_context.context(Tracker(PROOF), "../etc", onto=ONTO)


CURRENT = "https://w3id.org/intigraph/quechua/ns#aboutWorkItem"
LEGACY = ONTO + "aboutWorkItem"


@pytest.mark.parametrize("links", [(CURRENT,), (LEGACY,), (CURRENT, LEGACY)])
def test_episode_links_are_read_once_across_vocabularies(monkeypatch, known, links):
    from rdflib import Graph, URIRef

    graph = Graph()
    for link in links:
        graph.add((URIRef(EPISODE["act"]), URIRef(link), URIRef(ONTO + "aegis-edp")))

    def read(proof, query, timeout, *, verbose):
        return {"rows": [{k: str(v) for k, v in row.asdict().items()}
                         for row in graph.query(query)]}

    monkeypatch.setattr(work_context, "_root_query", read)
    monkeypatch.setattr(work_context, "_query", answer({})[0])
    text = work_context.render(work_context.context(Tracker(PROOF), "aegis-edp", onto=ONTO))
    assert text.count("record: " + EPISODE["act"]) == 1
    assert CURRENT in text and LEGACY in text


@pytest.mark.parametrize("reply", [
    {"rows": [], "partial": True},
    {"rows": [{}]},
    {"rows": [dict(EPISODE, act=f"urn:episode:{i}") for i in range(work_context.EPISODES + 1)]},
])
def test_incomplete_episode_results_are_unknown(monkeypatch, known, reply):
    monkeypatch.setattr(work_context, "_root_query", lambda *a, **kw: reply)
    monkeypatch.setattr(work_context, "_query", answer({})[0])
    text = work_context.render(work_context.context(Tracker(PROOF), "aegis-edp", onto=ONTO))
    assert "episodes: UNKNOWN" in text


def test_multiple_metadata_rows_do_not_repeat_an_episode(monkeypatch, known):
    _, text, _ = run(monkeypatch, {"aboutWorkItem": [EPISODE, dict(EPISODE, label="other")]})
    assert text.count("record: " + EPISODE["act"]) == 1


@pytest.mark.parametrize("configured, dual", [(False, False), (True, False), (True, True)])
def test_context_vocabulary_aliases(monkeypatch, known, configured, dual):
    from rdflib import Graph, URIRef
    from shantytown import config, operator_policy

    old = "https://old.example/quechua/ns#"
    canonical = "https://w3id.org/intigraph/quechua/ns#"
    policy = config.OperatorPolicy(vocabulary_aliases=(old,) if configured else ())
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)
    graph = Graph()
    for ns in (old, canonical) if dual else (old,):
        for predicate in ("aboutWorkItem", "trackedBy"):
            graph.add((URIRef(ONTO + "om-one"), URIRef(ns + predicate), URIRef(ONTO + "one")))

    def read(proof, query, timeout, *, verbose):
        rows = [row.asdict() for row in graph.query(query)]
        # Check the query itself before any client-side deduplication.
        assert len(rows) == int(configured)
        return {"rows": rows}

    monkeypatch.setattr(work_context, "_root_query", read)
    monkeypatch.setattr(work_context, "_query", answer({})[0])
    ctx = work_context.context(Tracker(PROOF), "one", onto=ONTO)
    for section, predicate in zip(ctx.sections[1:], ("aboutWorkItem", "trackedBy"), strict=True):
        assert section.unknown is None
        assert len(section.rows) == int(configured)
        assert (old + predicate in section.checked) == configured
        assert canonical + predicate in section.checked
