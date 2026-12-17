from shantytown.config import OperatorPolicy
from shantytown.directive_rank import annotate, action, details, load, link_query, MAX_LINKS


def test_direct_and_typed_epic_links_require_recorded_ancestry():
    rows = [{'id': 'a', 'issue_type': 'epic'}, {'id': 'a.2.3'},
            {'id': 'other', 'parent': 'a'}, {'id': 'child', 'parent': 'other'}]
    result = annotate(rows, {'a': {'om-real'}})
    assert result[0]['directive_links'] == ['om-real']
    assert result[1]['directive_links'] == []
    assert result[3]['directive_links'] == ['om-real via a']
    assert result[2]['directive_links'] == ['om-real via a']


def test_label_inheritance_cycles_and_stale_flags():
    rows = [{'id': 'a', 'issue_type': 'epic', 'labels': ['operator-directive'], 'parent': 'b'},
            {'id': 'b', 'parent': 'a'}, {'id': 'c', 'directive_links': ['stale']}]
    result = annotate(rows, {})
    assert result[1]['directive_links'] == ['label:operator-directive via a']
    assert result[2]['directive_links'] == []


def test_unknown_is_not_no_and_label_positive_survives_outage():
    rows = [{'id': 'a'}, {'id': 'b', 'labels': ['operator-directive']}]
    def broken(root):
        raise TimeoutError()
    result = load(None, rows, reader=broken)
    assert result[0]['directive_links'] is None and 'UNKNOWN' in details(result[0])
    assert result[1]['directive_links'] == ['label:operator-directive']


def test_suggestions_keep_priority_and_require_explicit_link():
    assert '--lane now' in action({'id': 'a', 'priority': 0, 'status': 'in_progress', 'directive_links': ['om-x']})
    assert '--lane next' in action({'id': 'a', 'priority': 0, 'directive_links': ['om-x']})
    assert '--lane later' in action({'id': 'a', 'priority': 1, 'directive_links': ['om-x']})
    assert 'inspect directive' in action({'id': 'a', 'directive_links': None})


def test_query_has_flat_links_and_sentinel_without_ancestry_join():
    query = link_query('https://example.invalid/ontology/', policy=OperatorPolicy())
    assert f'LIMIT {MAX_LINKS+1}' in query
    assert 'aboutWorkItem' in query and 'trackedBy' in query
    assert 'parent' not in query and 'SELECT DISTINCT (STR(?d)' in query


def test_live_reader_filters_names_and_maps_exact_target_identities(monkeypatch):
    import json
    from shantytown import _deadline_http, operator_policy, quipu
    from shantytown.directive_rank import read_links
    onto = 'https://example.invalid/ontology/'
    monkeypatch.setattr(quipu, 'resolve_onto', lambda **kw: onto)
    monkeypatch.setattr(quipu, 'resolve_server', lambda **kw: 'https://example.invalid')
    rows = [{'directive': onto+'om-real', 'target': onto+'a'},
            {'directive': onto+'operator-directive-real', 'target': 'https://seeds.local/item/b'},
            {'directive': onto+'om-admin', 'kind': 'admin-ruling', 'target': onto+'c'},
            {'directive': onto+'new', 'kind': 'operator', 'target': onto+'d'},
            {'directive': onto+'admin-ruling', 'target': onto+'c'},
            {'directive': 'https://foreign.invalid/om-fake', 'target': onto+'c'}]
    calls = []
    def post(url, body, headers, **budgets):
        calls.append((url, json.loads(body), budgets))
        return json.dumps({'rows': rows, 'count': len(rows), 'truncated': False})
    monkeypatch.setattr(_deadline_http, 'post', post)
    assert read_links(None) == {'a': {'om-real'}, 'b': {'operator-directive-real'}, 'd': {'new'}}
    assert len(calls) == 1 and calls[0][2]['timeout'] == 5
    assert 'directiveKind' in calls[0][1]['query']
    assert '(STR(?t) AS ?target)' in calls[0][1]['query']


def test_reader_refuses_malformed_partial_and_overflow_responses(monkeypatch):
    import json
    import pytest
    from shantytown import _deadline_http, quipu
    from shantytown.directive_rank import read_links
    monkeypatch.setattr(quipu, 'resolve_onto', lambda **kw: 'https://example.invalid/')
    monkeypatch.setattr(quipu, 'resolve_server', lambda **kw: 'https://example.invalid')
    for payload in ([], {}, {'rows': [], 'count': 0, 'truncated': True},
                    {'rows': [], 'count': 1, 'truncated': False},
                    {'rows': [{}], 'count': 1, 'truncated': False},
                    {'rows': [{}] * (MAX_LINKS+1), 'count': MAX_LINKS+1, 'truncated': False}):
        monkeypatch.setattr(_deadline_http, 'post', lambda *a, **kw: json.dumps(payload))
        with pytest.raises(ValueError):
            read_links(None)


def test_plate_signal_preserves_explicit_rank_priority_lifecycle_and_lanes():
    from shantytown.protocols import plate_key
    def key(ident, directive=False, **kw):
        return plate_key(kw.pop('status', 'open'), kw.pop('priority', 1), ident,
                         directive=directive, **kw)
    assert key('z', True) < key('a')
    assert key('a', priority=0) < key('z', True)
    assert key('a', rank='1') < key('z', True, rank='2')
    assert key('a', status='in_progress') < key('z', True)
    assert key('a', lane='now') < key('z', True, lane='next')
    assert key('z', True, lane='next', priority=4) < key('a', lane='next', priority=0)


def test_no_signal_preserves_relative_order_and_input_rows_are_unchanged():
    from shantytown.protocols import plate_key
    rows = [{'id': 'a', 'rank': '2'}, {'id': 'b', 'rank': '1'}, {'id': 'c'}]
    before = repr(rows)
    marked = annotate(rows, {})
    assert repr(rows) == before
    order = lambda r: plate_key('open', 1, r['id'], rank=r.get('rank'))
    assert [r['id'] for r in sorted(rows, key=order)] == ['b', 'a', 'c']
    marked_order = lambda r: plate_key('open', 1, r['id'], rank=r.get('rank'), directive=bool(r['directive_links']))
    assert [r['id'] for r in sorted(marked, key=marked_order)] == ['b', 'a', 'c']
    assert all(r['directive_links'] == [] for r in marked)


def test_later_suggestion_names_an_exact_rank_before_existing_later_work():
    result = load(None, [{'id': 'old', 'lane': 'later', 'rank': '-2.5'},
                         {'id': 'directive', 'priority': 1, 'labels': ['operator-directive']}], reader=lambda root: {})
    assert '--lane later --rank -3.5' in action(result[1])


def test_flat_parent_index_carries_label_ancestry_outside_candidate_rows():
    from shantytown.directive_rank import Links
    links = Links()
    links['epic'] = {'label:operator-directive'}
    links.epics.add('epic')
    links.parents['child'] = {'epic'}
    assert annotate([{'id': 'child'}], links)[0]['directive_links'] == ['label:operator-directive via epic']


def test_non_epic_parent_cannot_promote_child():
    rows = [{'id': 'parent', 'issue_type': 'task'}, {'id': 'child', 'parent': 'parent'}]
    assert annotate(rows, {'parent': {'om-real'}})[1]['directive_links'] == []


def test_graph_epic_outside_plate_and_one_read_per_tracker(monkeypatch):
    import json
    from types import SimpleNamespace
    from shantytown import _deadline_http, quipu, sd
    onto = 'https://example.invalid/'
    target = 'https://seeds.local/item/'
    monkeypatch.setattr(quipu, 'resolve_onto', lambda **kw: onto)
    calls = []

    def post(url, body, headers, **budgets):
        calls.append(json.loads(body)['query'])
        rows = [{'directive': onto+'new', 'target': onto+'parent', 'kind': 'operator'},
                {'directive': 'parent:'+target+'child', 'target': target+'parent'},
                {'directive': 'epic', 'target': target+'parent'}]
        return json.dumps({'rows': rows, 'count': len(rows), 'truncated': False})

    monkeypatch.setattr(_deadline_http, 'post', post)
    tracker = object.__new__(sd.SdTracker)
    monkeypatch.setattr(tracker, 'prove_store', lambda: SimpleNamespace(quipu_url=onto, graph=onto))
    for _ in range(2):
        assert tracker.directive_rows([{'id': 'child'}])[0]['directive_links'] == ['new via parent']
    assert len(calls) == 1 and 'issueType> "epic"' in calls[0]


def test_closed_evidence_leaves_do_not_exhaust_parent_budget(monkeypatch):
    import json
    from types import SimpleNamespace
    import pytest
    from rdflib import Dataset, Literal, Namespace, URIRef
    from shantytown import _deadline_http, operator_policy, quipu
    from shantytown.directive_rank import read_links

    onto = 'https://example.invalid/'
    proof = SimpleNamespace(quipu_url=onto, graph=onto + 'project')
    monkeypatch.setattr(quipu, 'resolve_onto', lambda **kw: onto)
    label = operator_policy.current(None).directive_label
    data = Dataset()
    shared = data.graph(URIRef(proof.graph))
    ephemeral = data.graph(URIRef(proof.graph + '#seeds-ephemeral'))
    item = Namespace('https://seeds.local/item/')
    schema = Namespace('https://schema.org/')
    seeds = Namespace('https://seeds.local/ontology/')
    shared.add((item.epic, seeds.issueType, Literal('epic')))
    shared.add((item.epic, schema.keywords, Literal(label)))
    shared.add((item.middle, schema.isPartOf, item.epic))
    shared.add((item.middle, seeds.status, Literal('closed')))
    ephemeral.add((item.live, schema.isPartOf, item.middle))
    ephemeral.add((item.live, seeds.status, Literal('in_progress')))
    for i in range(4097):
        child = item[f'evidence{i}']
        shared.add((child, schema.isPartOf, item.middle))
        shared.add((child, seeds.status, Literal('closed')))

    def post(url, body, headers, **budgets):
        rows = [{str(k): str(v) for k, v in row.asdict().items()}
                for row in data.query(json.loads(body)['query'])]
        return json.dumps({'rows': rows, 'count': len(rows), 'truncated': False})

    monkeypatch.setattr(_deadline_http, 'post', post)
    links = read_links(None, proof=proof)
    assert links.parents == {'live': {'middle'}, 'middle': {'epic'}}
    assert annotate([{'id': 'live'}], links)[0]['directive_links'] == [f'label:{label} via epic']

    shared.remove((None, seeds.status, Literal('closed')))
    with pytest.raises(ValueError, match='completeness UNKNOWN'):
        read_links(None, proof=proof)


def test_legacy_directive_links_require_configured_vocabulary():
    from rdflib import Graph

    onto = "https://example.test/ontology/"
    old = "https://example.test/old#"
    graph = Graph().parse(data=f"""
        <{onto}om-one> a <{old}Directive> ; <{old}trackedBy> <{onto}one> .
        <{onto}om-two> a <{old}Directive> ; <{old}aboutWorkItem> <{onto}two> .
    """, format="turtle")
    assert not list(graph.query(link_query(onto, policy=OperatorPolicy())))
    policy = OperatorPolicy(vocabulary_aliases=(old,))
    assert {(str(row.directive), str(row.target)) for row in graph.query(link_query(onto, policy=policy))} == {
        (onto + "om-one", onto + "one"), (onto + "om-two", onto + "two"),
    }
