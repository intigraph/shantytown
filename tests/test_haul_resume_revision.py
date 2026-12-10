"""Revision probes must save hydration without suppressing changed work."""
from types import SimpleNamespace

import pytest

from shantytown import stop_event
from shantytown.sd import SdTracker, StoreProof


def test_revision_change_resets_exponential_backoff(tmp_path):
    stop_event._mark_haul_resume(tmp_path, 'worker', 'task', now=1000, revision=1)
    assert not stop_event._allow_haul_resume(tmp_path, 'worker', 'task', now=1001, revision=1)
    assert stop_event._allow_haul_resume(tmp_path, 'worker', 'task', now=1001, revision=2)
    stop_event._mark_haul_resume(tmp_path, 'worker', 'task', now=1001, revision=2)
    assert stop_event._allow_haul_resume(tmp_path, 'worker', 'task', now=1061, revision=2)


@pytest.mark.parametrize('current, waiting', [(1, True), (2, False), (None, False),
                                            (True, False), ('1', False)])
def test_revision_probe_precedes_hydration(tmp_path, monkeypatch, current, waiting):
    monkeypatch.setattr(stop_event.time, 'time', lambda: 1001)
    monkeypatch.setattr(stop_event, '_ceiling_took_the_stop', lambda *a: (False, None))
    stop_event._mark_haul_resume(tmp_path, 'worker', 'task', now=1000, revision=1)
    calls = []
    def revision(identifier):
        calls.append(identifier)
        return current
    tracker = SimpleNamespace(haul_resume_revision=revision)
    assert stop_event._haul_resume_waiting(tmp_path, 'worker', tracker) is waiting
    assert calls == ['task']


def test_unreadable_marker_or_revision_falls_through(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_event.time, 'time', lambda: 1001)
    def unreadable(identifier):
        raise RuntimeError('revision UNKNOWN')
    tracker = SimpleNamespace(haul_resume_revision=unreadable)
    assert not stop_event._haul_resume_waiting(tmp_path, 'worker', tracker)
    stop_event._mark_haul_resume(tmp_path, 'worker', 'task', now=1000, revision=1)
    assert not stop_event._haul_resume_waiting(tmp_path, 'worker', tracker)
    stop_event._haul_resume_marker(tmp_path, 'worker').write_text('broken')
    assert stop_event._allow_haul_resume(tmp_path, 'worker', 'task', revision=1)


def test_due_prompt_does_not_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_event.time, 'time', lambda: 1060)
    stop_event._mark_haul_resume(tmp_path, 'worker', 'task', now=1000, revision=1)
    def unexpected(identifier):
        pytest.fail('due prompt needs hydration, not a probe')
    assert not stop_event._haul_resume_waiting(
        tmp_path, 'worker', SimpleNamespace(haul_resume_revision=unexpected))


@pytest.mark.parametrize('rows, expected', [([{'revision': 3}], 3), ([], None),
    ([{'revision': 1}, {'revision': 2}], None), ([{'revision': True}], None)])
def test_native_probe_is_exact_and_bounded(monkeypatch, rows, expected):
    from shantytown import seeds_plate
    tracker = SdTracker(quipu='http://example.test', prefix='task')
    proof = StoreProof('--quipu', None, tracker.quipu, 'task', 'urn:board')
    monkeypatch.setattr(tracker, 'prove_store', lambda: proof)
    queries = []
    def query(proof, sparql, timeout):
        queries.append(sparql)
        return {'rows': rows}
    monkeypatch.setattr(seeds_plate, '_query', query)
    assert tracker.haul_resume_revision('task-1') == expected
    assert len(queries) == 1
    assert 'GRAPH <urn:board>' in queries[0]
    assert '<https://schema.org/version>' in queries[0]
    assert 'ontology/revision' not in queries[0]
    assert 'identifier> "task-1"' in queries[0]
    assert queries[0].endswith('LIMIT 2')


def test_haul_skips_full_store_read_until_revision_changes(tmp_path, monkeypatch, capsys):
    from shantytown import feed_check
    from shantytown.answer import Answer
    from shantytown.protocols import Agent
    from test_haul import _Reg, _Panes

    clock = [1000.0]
    monkeypatch.setattr(stop_event.time, 'time', lambda: clock[0])
    row = {'id': 'task-1', 'title': 'finish work', 'assignee': 'worker', 'revision': 1}
    calls = []
    def active(owner):
        calls.append('hydrate')
        return Answer.complete_read([dict(row)], how='fake owner read')
    tracker = SimpleNamespace(haul_active_rows=active,
                              haul_resume_revision=lambda identifier: row['revision'])
    monkeypatch.setattr(feed_check, '_br_tracker', lambda *a: tracker)
    reg = _Reg([Agent(name='worker', role='worker', pane='p', harness='codex')])
    def stop():
        stop_event._haul(reg, _Panes({'p': 'ready'}), 'worker', tmp_path)
        return capsys.readouterr().out
    assert 'HAUL RESUME' in stop()
    calls.clear()
    clock[0] += 1
    assert stop() == ''
    assert calls == []
    row['revision'] += 1
    assert 'HAUL RESUME' in stop()
    assert calls == ['hydrate']


def test_backoff_still_checks_ceiling_once(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_event.time, 'time', lambda: 1001)
    stop_event._mark_haul_resume(tmp_path, 'worker', 'task', now=1000, revision=1)
    ceilings = []
    def ceiling(*args):
        ceilings.append(args)
        return True, None
    monkeypatch.setattr(stop_event, '_ceiling_took_the_stop', ceiling)
    tracker = SimpleNamespace(haul_resume_revision=lambda identifier: 1)
    assert stop_event._haul_resume_waiting(tmp_path, 'worker', tracker)
    assert len(ceilings) == 1
