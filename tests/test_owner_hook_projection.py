"""One Stop pays for one owner projection, shared by its hook processes."""
import json
import re
import sys
import threading
import types

import pytest
from shantytown import seeds_plate as plate, seeds_read_cache as cache
from shantytown import query_identity
from shantytown.owner_display_cache import hook_reads, display_reads
from test_seeds_plate_projection import PROOF, fields, answer, change_answer


def rich(id, **overrides):
    # Every field any hook shape hydrates: FIELDS, the native revision and notes.
    extra = {plate.SCHEMA + 'version': 7, plate.SEEDS + 'ontology/notes': 'waiting on CI'}
    subject = plate.SEEDS + 'item/' + id
    return fields(id, **overrides) + [
        dict(subject=subject, graph=PROOF.graph, predicate=k, value=v) for k, v in extra.items()]


@pytest.fixture
def owner_wire(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setenv('CLAUDE_CODE_SESSION_ID', 'session-a')
    for name in ('ST_SEEDS_READ_CACHE', 'QUIPU_SESSION', 'SEEDS_SESSION'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cache, '_watermark', lambda *a: ('owner-fixture', 10))
    state = dict(queries=0, fail=False)
    mutex = threading.Lock()
    wire = (rich('test-active', status='in_progress')
            + rich('test-ready', status='open'))

    class Response:
        status = 200
        asked = ''
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size):
            # Like the store: a field read returns only the predicates it names.
            rows = [r for r in wire if 'predicate' not in r or r['predicate'] in self.asked
                    or 'ontology/status' in r['predicate']]
            if '?predicate' in self.asked:
                # ...and only for the subjects it names.
                rows = [r for r in rows if r['subject'] in self.asked]
            if self.asked.startswith('SELECT (STR(?s) AS ?subject) ?graph') and '?predicate' not in self.asked:
                # A candidate read selects only the statuses it names.
                status = {r['subject']: r['value'] for r in wire
                          if r['predicate'].endswith('ontology/status')}
                values = re.findall(r'VALUES \?st \{([^}]*)\}', self.asked)
                def selected(value):
                    term = json.dumps(value)
                    return ('ontology/status> ' + term in self.asked
                            or any(term in group for group in values))
                rows = [r for r in rows if selected(status[r['subject']])]
            return json.dumps(answer(rows)).encode()

    def send(request, timeout):
        if request.get_method() == 'GET':
            response = Response()
            response.read = lambda size: json.dumps(
                change_answer(request, 'owner-fixture', 10)).encode()
            return response
        with mutex:
            state['queries'] += 1
        if state['fail']:
            raise ValueError('fixture refusal')
        response = Response()
        response.asked = json.loads(request.data)['query']
        return response

    monkeypatch.setattr(plate, 'urlopen', send)
    return state


def roster():      # stop_event send/drain: the crew roster capacity read
    return plate.owner_rows(PROOF, None, plate_owners=('worker',), capacity=True)


def decision():    # the agent-scoped plate decision read
    return plate.owner_rows(PROOF, 'worker', decision=True)


def haul():        # stop_event haul: the worker's active feed
    return plate.owner_rows(PROOF, None, feed_owners=('worker',), active_only=True,
                            include_waits=True)


def one_projection(owner_wire):
    plate.owner_rows(PROOF, None, plate_owners=('worker',), capacity=True,
                     include_waits=True).exact()
    count = owner_wire['queries']
    forget()
    owner_wire['queries'] = 0
    return count


def forget():
    cache.invalidate_stale()
    for pattern in ('read-*.json', 'mark-*.json'):
        for entry in cache._directory().glob(pattern):
            entry.unlink()


def test_the_three_hook_shapes_of_one_stop_cost_one_projection(owner_wire, monkeypatch):
    recorded = []
    monkeypatch.setattr(plate.owner_plate_metrics, "_record", lambda *args: recorded.append(args))
    per_projection = one_projection(owner_wire)
    recorded.clear()
    answers = []
    for shape in (roster, decision, haul):     # one hook process each
        with hook_reads():
            answers.append(shape())
    assert all(a.complete for a in answers)
    assert owner_wire['queries'] == per_projection
    assert recorded == [('ok', False)] * 3


def test_each_shape_keeps_its_own_statuses(owner_wire):
    with hook_reads():
        rostered, decided, hauled = roster().exact(), decision().exact(), haul().exact()
    assert {r['id'] for r in rostered} == {'test-active', 'test-ready'}
    assert {r['id'] for r in decided} == {'test-active', 'test-ready'}
    assert [r['id'] for r in hauled] == ['test-active']


def test_a_refused_projection_is_unknown_for_every_shape(owner_wire):
    owner_wire['fail'] = True
    with hook_reads():
        answers = [roster(), decision(), haul()]
    assert not any(a.complete for a in answers)
    assert all(a.caveat for a in answers)


def test_another_session_does_not_reuse_the_share(owner_wire, monkeypatch):
    with hook_reads():
        roster().exact()
    first = owner_wire['queries']
    for pattern in ('read-*.json', 'mark-*.json'):   # the exact tier is not under test
        for entry in cache._directory().glob(pattern):
            entry.unlink()
    monkeypatch.setenv('CLAUDE_CODE_SESSION_ID', 'session-b')
    with hook_reads():
        roster().exact()
    assert owner_wire['queries'] == 2 * first


def test_display_reads_outside_a_hook_keep_their_own_shapes(owner_wire):
    per_projection = one_projection(owner_wire)
    with display_reads():
        roster().exact(), haul().exact()
    assert owner_wire['queries'] == 2 * per_projection


def test_an_undeclared_module_entry_names_its_source(monkeypatch):
    for name in ('QUIPU_SOURCE',):
        monkeypatch.delenv(name, raising=False)
    main = types.SimpleNamespace(__spec__=types.SimpleNamespace(name='shantytown.stop_failure'))
    monkeypatch.setitem(sys.modules, '__main__', main)
    assert query_identity.read_context()['QUIPU_SOURCE'] == 'st-mod-stop_failure'
    with query_identity.declared_command('stop_event'):
        assert query_identity.read_context()['QUIPU_SOURCE'] == 'st-stop_event'
    monkeypatch.setitem(sys.modules, '__main__', types.SimpleNamespace(__spec__=None))
    monkeypatch.setattr(sys, 'argv', ['pytest'])
    assert query_identity.read_context()['QUIPU_SOURCE'] == 'shantytown'


def test_each_hook_shape_answers_exactly_what_its_own_read_answered(owner_wire):
    # Review point 1: the canonical projection is a field SUPERSET of every
    # shape, and each derived answer equals that shape's own projection.
    own = {}
    for shape in (roster, decision, haul):
        forget()
        own[shape.__name__] = shape().exact()       # no hook scope: its own query
    forget()
    with hook_reads():
        shared = {shape.__name__: shape().exact() for shape in (roster, decision, haul)}
    assert shared == own
    assert own['haul'][0]['notes'] == 'waiting on CI'
    assert all(row['revision'] == 7 for rows in own.values() for row in rows)


def test_a_write_inside_the_window_is_never_answered_from_the_share(owner_wire):
    # Review point 2: an st write (a claim) bumps the owner-display generation,
    # so the next hook read inside the 5 s window refetches.
    with hook_reads():
        roster().exact()
    first = owner_wire['queries']
    for pattern in ('read-*.json', 'mark-*.json'):   # the exact tier is not under test
        for entry in cache._directory().glob(pattern):
            entry.unlink()
    cache.invalidate_stale()                          # what SdTracker._bd does after a write
    with hook_reads():
        haul().exact()
    assert owner_wire['queries'] == 2 * first
