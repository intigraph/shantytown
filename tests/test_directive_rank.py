from shantytown.directive_rank import annotate, action, details, load, link_query, MAX_LINKS


def test_direct_and_dotted_and_explicit_parent_links():
    rows = [{'id': 'a'}, {'id': 'a.2.3'}, {'id': 'other', 'parent': 'a'}]
    result = annotate(rows, {'a': {'om-real'}})
    assert result[0]['directive_links'] == ['om-real']
    assert result[1]['directive_links'] == ['om-real via a']
    assert result[2]['directive_links'] == ['om-real via a']


def test_label_inheritance_cycles_and_stale_flags():
    rows = [{'id': 'a', 'labels': ['operator-directive'], 'parent': 'b'},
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
    query = link_query('https://example.invalid/ontology/')
    assert f'LIMIT {MAX_LINKS+1}' in query
    assert 'aboutWorkItem' in query and 'trackedBy' in query
    assert 'parent' not in query and 'SELECT DISTINCT (STR(?d)' in query


def test_live_reader_filters_names_and_maps_exact_target_identities(monkeypatch):
    import json
    from shantytown import _deadline_http, quipu
    from shantytown.directive_rank import read_links
    onto = 'https://example.invalid/ontology/'
    monkeypatch.setattr(quipu, 'resolve_onto', lambda **kw: onto)
    monkeypatch.setattr(quipu, 'resolve_server', lambda **kw: 'https://example.invalid')
    rows = [{'directive': onto+'om-real', 'target': onto+'a'},
            {'directive': onto+'operator-directive-real', 'target': 'https://seeds.local/item/b'},
            {'directive': onto+'admin-ruling', 'target': onto+'c'},
            {'directive': 'https://foreign.invalid/om-fake', 'target': onto+'c'}]
    calls = []
    def post(url, body, headers, **budgets):
        calls.append((url, json.loads(body), budgets))
        return json.dumps({'rows': rows, 'count': len(rows), 'truncated': False})
    monkeypatch.setattr(_deadline_http, 'post', post)
    assert read_links(None) == {'a': {'om-real'}, 'b': {'operator-directive-real'}}
    assert len(calls) == 1 and calls[0][2]['timeout'] == 2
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
    links.parents['child'] = {'epic'}
    assert annotate([{'id': 'child'}], links)[0]['directive_links'] == ['label:operator-directive via epic']


def test_selected_root_drives_query_response_and_local_labels(tmp_path, monkeypatch):
    import json
    from shantytown import _deadline_http, config, operator_policy, quipu
    from shantytown.directive_rank import read_links

    policy = config.OperatorPolicy(name="avery", vocabulary_aliases=("https://old.example/ns#",))
    monkeypatch.setattr(operator_policy, "current",
                        lambda root=None: policy if root == tmp_path else config.OperatorPolicy())
    onto = "https://example.invalid/ontology/"
    monkeypatch.setattr(quipu, "resolve_onto", lambda **kw: onto)
    monkeypatch.setattr(quipu, "resolve_server", lambda **kw: "https://example.invalid")
    queries = []

    def post(url, body, headers, **budgets):
        queries.append(json.loads(body)["query"])
        rows = [{"directive": onto + "avery-directive-one", "target": onto + "a"},
                {"directive": "label:avery-directive", "target": onto + "b"}]
        return json.dumps({"rows": rows, "count": len(rows), "truncated": False})

    monkeypatch.setattr(_deadline_http, "post", post)
    rows = [{"id": "a"}, {"id": "b"}, {"id": "c", "labels": ["avery-directive"]}]
    marked = load(tmp_path, rows, reader=read_links)
    assert "https://old.example/ns#Directive" in queries[0]
    assert "avery-directive-" in queries[0]
    assert [row["directive_links"] for row in marked] == [
        ["avery-directive-one"], ["label:avery-directive"], ["label:avery-directive"]]
