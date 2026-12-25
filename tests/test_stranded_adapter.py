"""Real composition with synthetic registry, process, inbox and CAS boundaries."""
import copy
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from shantytown.answer import Answer
from shantytown.files import FilesRegistry
from shantytown.inbox import FilesInbox
from shantytown.owned_work import OwnedWork
from shantytown.protocols import Agent
from shantytown.stopped import FilesStops
from shantytown.stranded_adapter import sweep


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'observe')
    monkeypatch.setattr('shantytown.deployment.local_host', lambda _: 'test-host')
    cards = {
        'worker': Agent('worker', 'worker', reports_to='lead', pane='worker', host='test-host'),
        'lead': Agent('lead', 'lead', reports_to='admin', pane='lead', host='test-host'),
        'admin': Agent('admin', 'administrator', pane='admin', host='test-host'),
        'remote': Agent('remote', 'worker', pane='remote', host='other-host'),
    }
    registry = SimpleNamespace(all=lambda: Answer.complete_read(list(cards.values()), how='fixture'),
                               get=lambda name: cards[name])
    row = dict(id='work-1', assignee='worker', status='in_progress', priority=0, title='work', labels=[])
    tracker = SimpleNamespace(stranded_rows=lambda owners: [dict(row)])
    states = dict(worker='down', lead='down', admin='live', remote='down')
    panes = SimpleNamespace(owner_state=lambda pane: states[pane])
    inbox = FilesInbox(tmp_path / 'inbox')
    return SimpleNamespace(root=tmp_path, cards=cards, registry=registry, tracker=tracker,
                           row=row, states=states, panes=panes, inbox=inbox)


def run(world, now=0):
    return sweep(world.root, world.registry, world.tracker, world.panes, world.inbox, now=now)


def test_error_routes_past_down_lead_and_persistent_held_reader_fact(setup):
    run(setup)
    assert not setup.inbox.unread('admin')
    run(setup, 3601)
    messages = setup.inbox.unread('admin')
    assert len(messages) == 1 and 'work-1' in messages[0].body
    state = OwnedWork(setup.root).snapshot()['worker']
    assert state['state'] == 'stopped' and state['graph_observed_at'] == 3601
    from shantytown.owned_work_graph import fact
    _, payload, _ = fact('worker', state, 'https://example.test/ontology/', 'test-source')
    assert json.loads(payload)['state'] == 'stopped'
    run(setup, 3610)
    assert len(setup.inbox.unread('admin')) == 1
    setup.states['worker'] = 'live'
    run(setup, 3620)
    assert OwnedWork(setup.root).snapshot()['worker']['state'] == 'live'


@pytest.mark.parametrize('host', [None, 'other-host'])
def test_foreign_or_unscoped_owner_is_unknown_never_down(setup, host):
    setup.cards['worker'] = replace(setup.cards['worker'], host=host)
    assert run(setup) == [('work-1', 'owner liveness UNKNOWN')]
    assert not setup.inbox.unread('admin')
    assert OwnedWork(setup.root).snapshot() == {}


def test_intent_resume_keeps_owner_and_no_brief_attention(setup):
    FilesStops(setup.root / 'stopped').record('worker', 0, resume_at='2999-01-01T00:00:00Z')
    assert ('work-1', 'needs attention') in run(setup)
    assert len(setup.inbox.unread('admin')) == 1
    assert OwnedWork(setup.root).snapshot() == {}


def test_malformed_stop_store_refuses_not_an_absent_hold(setup):
    directory = setup.root / 'stopped'
    directory.mkdir()
    (directory / 'worker.json').write_text('{broken')
    with pytest.raises(Exception, match='unreadable'):
        run(setup)
    assert not setup.inbox.unread('admin')


def test_release_mode_requires_actual_revision_adapter(setup, monkeypatch):
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    with pytest.raises(ValueError, match='revision-fenced'):
        run(setup)


def test_unknown_host_refuses_before_board_read(setup, monkeypatch):
    monkeypatch.setattr('shantytown.deployment.local_host', lambda _: None)
    with pytest.raises(ValueError, match='host scope UNKNOWN'):
        run(setup)


def test_dated_stop_roundtrip_and_legacy_compatibility(tmp_path):
    store = FilesStops(tmp_path)
    store.record('new', 1, reason='resume later', resume_at='2027-01-01T00:00:00Z')
    store.record('old', 1, reason='old record')
    assert store.get('new').resume_at == '2027-01-01T00:00:00Z'
    assert store.get('old').resume_at is None


def test_invalid_resume_date_refuses_before_stop_mutation(monkeypatch, tmp_path):
    from shantytown import cli
    monkeypatch.setattr(cli, '_stop_locked', lambda _: pytest.fail('stop mutated'))
    args = SimpleNamespace(resume_at='not-a-date', root=tmp_path, agent='worker', dry_run=False)
    assert cli._cmd_stop(args) == 2


def test_lifecycle_lock_reentrant_and_serializes_other_thread(tmp_path):
    from shantytown.cycle import lifecycle_lock
    from threading import Event, Thread
    entered, waiting = Event(), Event()
    def other():
        waiting.set()
        with lifecycle_lock(tmp_path, 'worker'):
            entered.set()
    with lifecycle_lock(tmp_path, 'worker'):
        with lifecycle_lock(tmp_path, 'worker'):
            thread = Thread(target=other)
            thread.start()
            assert waiting.wait(2)
            assert not entered.wait(.05)
    thread.join(2)
    assert entered.is_set() and not thread.is_alive()


def test_every_real_launch_takes_lifecycle_lock_before_admission(monkeypatch, tmp_path):
    from shantytown import cli
    from contextlib import contextmanager
    events = []
    @contextmanager
    def locked(root, name):
        events.append('lock')
        yield
        events.append('unlock')
    monkeypatch.setattr(cli.cycle_mod, 'lifecycle_lock', locked)
    monkeypatch.setattr(cli, '_launch_locked', lambda *a, **kw: events.append('admission') or 0)
    assert cli._launch(SimpleNamespace(root=tmp_path), setup_card := Agent('worker', 'worker'),
                       None, None) == 0
    assert events == ['lock', 'admission', 'unlock']
    events.clear()
    assert cli._launch(SimpleNamespace(root=tmp_path), setup_card, None, None, dry_run=True) == 0
    assert events == ['admission']


def test_undated_operator_stop_has_immediate_attention_in_observe(setup):
    FilesStops(setup.root / 'stopped').record('worker', 0, reason='operator hold')
    assert ('work-1', 'needs attention') in run(setup)
    assert ('work-1', 'needs attention') in run(setup, 100000)
    assert len(setup.inbox.unread('admin')) == 1
    assert OwnedWork(setup.root).snapshot() == {}


def test_positive_cycle_refusal_uses_priority_deadline_even_with_live_pane(setup):
    from shantytown.cycle import Requests
    path = Requests(setup.root).path
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'worker': {'requested_at': 0,
        'refused': {'reason': 'fixture dirty tree', 'paths': ['fixture']}}}))
    setup.states['worker'] = 'live'
    run(setup)
    run(setup, 1799)
    assert not setup.inbox.unread('admin')
    run(setup, 1800)
    assert len(setup.inbox.unread('admin')) == 1
    assert 'cycle refusal' in OwnedWork(setup.root).snapshot()['worker']['reason']
    path.write_text('{}')
    run(setup, 3610)
    assert OwnedWork(setup.root).snapshot()['worker']['state'] == 'live'


def test_malformed_cycle_ledger_is_unknown(setup):
    from shantytown.cycle import Requests
    path = Requests(setup.root).path
    path.parent.mkdir(parents=True)
    path.write_text('{malformed')
    assert run(setup) == [('work-1', 'owner liveness UNKNOWN')]
    assert run(setup, 9000) == [('work-1', 'owner liveness UNKNOWN')]
    assert not setup.inbox.unread('admin')


def test_complete_assignee_census_counts_300_parked_work_and_skips_inbox(setup):
    rows = [dict(setup.row, id=f'work-{i}', status='deferred',
                 defer_until='2999-01-01T00:00:00Z', labels=['blocked:external'],
                 title='parked work') for i in range(300)]
    rows += [dict(setup.row, id=f'message-{i}', title='inbox: preserved') for i in range(241)]
    scopes = []
    def census(owners):
        scopes.append(owners)
        return copy.deepcopy(rows)
    setup.tracker.stranded_rows = census
    setup.tracker.ranking_rows = lambda: pytest.fail('ranking is not a complete assignee census')
    FilesStops(setup.root / 'stopped').record('worker', 0, reason='operator hold')
    run(setup, 10)
    run(setup, 1810)
    findings = json.loads((setup.root / 'stranded-work/attention.json').read_text())
    assert len(findings) == 300
    assert all(row['release_due'] and row['evidence'] == 'operator-stopped'
               for row in findings.values())
    proof = json.loads((setup.root / 'stranded-work/census.json').read_text())
    assert proof['complete'] is True
    assert proof['owners']['worker'] == dict(work=300, release_due=300)
    assert proof['inbox_pointers'] == 'not read; never release candidates'
    assert scopes == [['admin', 'lead', 'worker']] * 2


@pytest.mark.parametrize('state', ['live', 'unknown'])
def test_stop_record_cannot_promote_live_or_unknown_process(setup, state):
    setup.states['worker'] = state
    FilesStops(setup.root / 'stopped').record('worker', 0, reason='operator hold')
    run(setup, 10)
    findings = json.loads((setup.root / 'stranded-work/attention.json').read_text())
    assert not any(row.get('release_due') for row in findings.values())
    assert not setup.inbox.unread('admin')


def test_release_mode_keeps_non_operator_classes_observe(setup, monkeypatch):
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    setup.row['status'] = 'open'
    setup.tracker.stranded_read = lambda _: copy.deepcopy(setup.row)
    setup.tracker.release_stranded = lambda *_: pytest.fail('unadmitted class released')
    run(setup, 0)
    run(setup, 3601)
    assert len(setup.inbox.unread('admin')) == 1
    findings = json.loads((setup.root / 'stranded-work/attention.json').read_text())
    assert findings['work-1']['attention']
    assert findings['work-1']['release_due'] is False


@pytest.mark.parametrize('ledger', ['{malformed', '{"worker":{"refused":{"reason":"old refusal","paths":[]}}}'])
def test_operator_stop_and_process_absence_are_not_hidden_by_old_cycle_ledger(setup, ledger):
    from shantytown.cycle import Requests
    path = Requests(setup.root).path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ledger)
    FilesStops(setup.root / 'stopped').record('worker', 0)
    run(setup, 10)
    run(setup, 1810)
    finding = json.loads((setup.root / 'stranded-work/attention.json').read_text())['work-1']
    assert finding['evidence'] == 'operator-stopped' and finding['release_due']


def test_stopped_administrator_cannot_receive_release_prerequisite(setup):
    setup.states['admin'] = 'down'
    FilesStops(setup.root / 'stopped').record('worker', 0)
    result = run(setup, 10)
    assert ('work-1', 'administrator route UNKNOWN; no release') in result
    assert not setup.inbox.unread('admin')


def test_natural_clock_census_matches_current_attention(setup):
    """The scheduled caller omits now; its coverage count must still be honest."""
    FilesStops(setup.root / 'stopped').record('worker', 0, reason='operator hold')
    assert ('work-1', 'needs attention') in sweep(
        setup.root, setup.registry, setup.tracker, setup.panes, setup.inbox)
    findings = json.loads((setup.root / 'stranded-work/attention.json').read_text())
    census = json.loads((setup.root / 'stranded-work/census.json').read_text())
    assert findings['work-1']['release_due'] is False
    assert census['checked_at'] == findings['work-1']['checked_at']
    assert census['owners']['worker'] == dict(work=1, release_due=0)


def test_whole_harness_stopped_releases_every_owned_item_in_one_pass(setup, monkeypatch):
    """aegis-byt fixture: a whole harness at 0 live, 32 assigned items.

    One tend pass must leave 0 items assigned to the stopped crew. In-progress
    work returns to open; deferred and blocked work keeps its status and its
    deferral; inbox pointers and a live owner's work are untouched. The admin
    gets ONE keyed notice per stopped owner, not one per item.
    """
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    monkeypatch.setattr('shantytown.stranded_adapter.checkpoint', lambda card: dict(
        worktree='/kept/' + card.name, branch='kept', head='0' * 40, checkpoint='kept'))
    harness = ['c1', 'c2', 'c3', 'c4', 'c5', 'c6']
    for name in harness:
        setup.cards[name] = Agent(name, 'worker', reports_to='lead', pane=name, host='test-host')
        setup.states[name] = 'down'
        FilesStops(setup.root / 'stopped').record(name, 0)  # undated operator stop
    setup.cards['alive'] = Agent('alive', 'worker', reports_to='lead', pane='alive', host='test-host')
    setup.states['alive'] = 'live'
    statuses = ['open', 'in_progress', 'deferred', 'blocked']
    store = {}
    for i in range(32):
        status = statuses[i % 4]
        store[f'work-{i}'] = dict(id=f'work-{i}', assignee=harness[i % 6], status=status,
            priority=i % 3, title='work', labels=[], revision=1,
            defer_until='2999-01-01T00:00:00Z' if status == 'deferred' else None)
    for i, extra in enumerate([dict(title='ASK operator: decide'), dict(labels=['desk']),
                               dict(labels=['needs-operator'], status='deferred')]):
        store[f'ask-{i}'] = dict(dict(id=f'ask-{i}', assignee=harness[i], status='open', priority=0,
            title='decision', labels=[], revision=1), **extra)
    for row in store.values():
        row['notes'] = 'checkpoint: ' + row['id']
    comments = {}
    store['message-1'] = dict(id='message-1', assignee='c1', status='open', priority=2,
                              title='inbox: pointer', labels=[], revision=1)
    store['live-1'] = dict(id='live-1', assignee='alive', status='open', priority=0,
                           title='work', labels=[], revision=1)
    before = copy.deepcopy(store)
    def release(row, comment, *, operator_stopped=False):
        current = store[row['id']]
        assert operator_stopped and current['revision'] == row['revision']
        comments[row['id']] = json.loads(comment)
        current.update(assignee='', revision=current['revision'] + 1,
                       status='open' if current['status'] == 'in_progress' else current['status'])
        return 'released'
    setup.tracker.stranded_rows = lambda owners: [copy.deepcopy(r) for r in store.values()]
    setup.tracker.stranded_read = lambda identity: copy.deepcopy(store[identity])
    setup.tracker.release_stranded = release

    run(setup, 10)
    run(setup, 14410)

    held = sorted(r['id'] for r in store.values()
                  if r['assignee'] in harness and not r['title'].startswith('inbox'))
    assert held == ['ask-0', 'ask-1', 'ask-2']  # ASK/desk class stays with its owner
    for identity, row in before.items():
        after = store[identity]
        assert after.get('notes') == row.get('notes')  # notes are never rewritten
        if identity.startswith('work-'):
            assert comments[identity]['original_owner'] == row['assignee']
            assert comments[identity]['worktree'] == '/kept/' + row['assignee']
        if identity in ('message-1', 'live-1') or identity.startswith('ask-'):
            assert after == row
        elif row['status'] == 'in_progress':
            assert after['status'] == 'open' and after['assignee'] == ''
        else:
            assert after['status'] == row['status'] and after['defer_until'] == row['defer_until']
    notices = setup.inbox.unread('admin')
    assert len(notices) == len(harness)
    assert all('operator-stopped' in n.body for n in notices)
    census = json.loads((setup.root / 'stranded-work/census.json').read_text())
    assert sum(c['work'] for n, c in census['owners'].items() if n in harness) == 35
    assert sum(c['release_due'] for n, c in census['owners'].items() if n in harness) == 32


def test_attention_notice_reads_back_as_delivered(setup):
    """Receipt readers match the marker at the START of the body (aegis-byt)."""
    run(setup, 0)
    run(setup, 3601)
    finding = json.loads((setup.root / 'stranded-work/attention.json').read_text())['work-1']
    assert finding['notice'] == 'delivered'
    message, = setup.inbox.unread('admin')
    assert message.body.startswith(finding['marker'] + ' ')


def test_operator_release_serves_priority_first_under_the_pass_cap(setup, monkeypatch):
    """With more release-due work than the cap, every P0/P1 item goes first."""
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    monkeypatch.setattr('shantytown.stranded_adapter.checkpoint', lambda card: dict(
        worktree='/kept', branch='kept', head='0' * 40, checkpoint='kept'))
    FilesStops(setup.root / 'stopped').record('worker', 0)
    store = {f'work-{i:03d}': dict(id=f'work-{i:03d}', assignee='worker', status='deferred',
             priority=4, title='parked', labels=[], revision=1) for i in range(60)}
    store.update({f'zz-hot-{i}': dict(id=f'zz-hot-{i}', assignee='worker', status='open',
                  priority=i % 2, title='work', labels=[], revision=1) for i in range(5)})
    def release(row, comment, *, operator_stopped=False):
        current = store[row['id']]
        current.update(assignee='', revision=current['revision'] + 1)
        return 'released'
    setup.tracker.stranded_rows = lambda owners: [copy.deepcopy(r) for r in store.values()]
    setup.tracker.stranded_read = lambda identity: copy.deepcopy(store[identity])
    setup.tracker.release_stranded = release
    run(setup, 10)
    run(setup, 1810)
    assert all(store[f'zz-hot-{i}']['assignee'] == '' for i in range(5))
    assert sum(r['assignee'] == '' for r in store.values()) == 40  # the cap holds


def test_two_items_per_stopped_owner_both_release_through_the_real_sd_readback(setup, monkeypatch):
    """aegis-byt close fixture: the real SdTracker CAS + read-back, 2 items per owner.

    The first live pass released one item per owner and fenced each owner on a
    false UNKNOWN. Here both items of every owner release in ONE pass.
    """
    from shantytown.sd import SdTracker
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    monkeypatch.setattr('shantytown.stranded_adapter.checkpoint', lambda card: dict(
        worktree='/kept/' + card.name, branch='kept', head='0' * 40, checkpoint='kept'))
    owners = ['c1', 'c2', 'c3']
    for name in owners:
        setup.cards[name] = Agent(name, 'worker', reports_to='lead', pane=name, host='test-host')
        setup.states[name] = 'down'
        FilesStops(setup.root / 'stopped').record(name, 0)
    store = {}
    for i, name in enumerate(owners):
        store[f'{name}-a'] = dict(id=f'{name}-a', assignee=name, status='open', priority=1,
                                  title='work', labels=[], revision=3)
        store[f'{name}-b'] = dict(id=f'{name}-b', assignee=name, status='deferred', priority=2,
                                  title='parked', labels=['blocked:external'], revision=7,
                                  defer_until='2999-01-01T00:00:00Z')
    store['desk-1'] = dict(id='desk-1', assignee='c1', status='open', priority=1,
                           title='DESK: publish release - needs GO', labels=[], revision=2)
    comments = {k: [dict(text='older')] for k in store}
    def full(identity):
        r = dict(store[identity])
        return dict(r, comments=list(comments[identity]), comments_total=len(comments[identity]),
                    comments_folded=0, dependency_count=1, dependents=[], updated_at='t%d' % r['revision'])
    tracker = SdTracker(store='/synthetic/store', prefix='work')
    def sdk(identity, *args):
        if args[0] == 'show':
            return SimpleNamespace(returncode=0, stdout=json.dumps([full(identity)]))
        assert args[0] == 'update'
        flags = dict(a.split('=', 1) for a in args[2:] if a.startswith('--') and '=' in a)
        item = store[identity]
        if int(flags['--if-revision']) != item['revision']:
            return SimpleNamespace(returncode=4, stdout='')
        item.update(assignee=None, revision=item['revision'] + 1)
        if flags.get('--status'):
            item['status'] = flags['--status']
        comments[identity].append(dict(text=flags['--transition-comment']))
        return SimpleNamespace(returncode=0, stdout='{}')
    monkeypatch.setattr(tracker, '_bd_for', sdk)
    monkeypatch.setattr(tracker, '_use_remote_projection', lambda: True)
    setup.tracker = SimpleNamespace(
        stranded_rows=lambda names: [copy.deepcopy(r) for r in store.values() if r['assignee'] in names],
        stranded_read=tracker.stranded_read, release_stranded=tracker.release_stranded)

    run(setup, 10)
    result = run(setup, 1810)

    assert not any('UNKNOWN' in f or 'unknown' in f for _, f in result), result
    for name in owners:
        assert store[f'{name}-a']['assignee'] is None and store[f'{name}-a']['status'] == 'open'
        assert store[f'{name}-b']['assignee'] is None and store[f'{name}-b']['status'] == 'deferred'
        assert store[f'{name}-b']['defer_until'] == '2999-01-01T00:00:00Z'
    assert store['desk-1']['assignee'] == 'c1'
    journal = json.loads((setup.root / 'stranded-work/release-intents.json').read_text())
    assert sorted(e['outcome'] for e in journal.values()) == ['released'] * 6


@pytest.mark.parametrize('phase', ['planned', 'inflight', 'drained'])
def test_operator_stop_sweep_preserves_deploy_reservation(setup, monkeypatch, phase):
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    FilesStops(setup.root / 'stopped').record('worker', 0)
    setup.row.update(labels=['deploy-operation'], revision=3,
                     agent_context={'deploy_admission': {'owner': 'worker', 'phase': phase}})
    before = copy.deepcopy(setup.row)
    def forbidden(*args, **kwargs):
        pytest.fail('deploy operation entered release path')
    setup.tracker.stranded_read = forbidden
    setup.tracker.release_stranded = forbidden
    assert run(setup, 10) == []
    assert setup.row == before
    assert not setup.inbox.unread('admin')
    census = json.loads((setup.root / 'stranded-work/census.json').read_text())
    assert census['owners']['worker'] == dict(work=1, release_due=0)


@pytest.mark.parametrize('priority,threshold', [(0, 1800), (1, 1800), (2, 14400), (4, 14400)])
def test_priority_release_boundary_preserves_immediate_attention(setup, monkeypatch, priority, threshold):
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    monkeypatch.setattr('shantytown.stranded_adapter.checkpoint', lambda card: dict(
        worktree='/kept', branch='kept', head='0' * 40, checkpoint='kept'))
    setup.row.update(priority=priority, revision=1)
    FilesStops(setup.root / 'stopped').record('worker', 0)
    writes = []
    setup.tracker.stranded_read = lambda _: dict(setup.row)
    def release(row, comment, **kwargs):
        writes.append(json.loads(comment))
        setup.row.update(assignee='', revision=2, status='open')
        return 'released'
    setup.tracker.release_stranded = release
    run(setup, 10)
    assert len(setup.inbox.unread('admin')) == 1
    run(setup, 10 + threshold - 1)
    assert not writes and setup.row['assignee'] == 'worker'
    run(setup, 10 + threshold)
    assert len(writes) == 1 and writes[0]['original_owner'] == 'worker'
    assert setup.row['assignee'] == ''


def test_owner_urgent_work_shortens_lower_priority_item_deadline(setup):
    FilesStops(setup.root / 'stopped').record('worker', 0)
    rows = [dict(setup.row, id='urgent', priority=1), dict(setup.row, id='later', priority=4)]
    setup.tracker.stranded_rows = lambda _: copy.deepcopy(rows)
    run(setup, 0)
    run(setup, 1799)
    assert not any(r['release_due'] for r in json.loads(
        (setup.root / 'stranded-work/attention.json').read_text()).values())
    run(setup, 1800)
    assert all(r['release_due'] for r in json.loads(
        (setup.root / 'stranded-work/attention.json').read_text()).values())


def test_dry_run_prints_due_plan_without_writing_any_boundary(setup):
    FilesStops(setup.root / 'stopped').record('worker', 0)
    run(setup, 10)  # Historical observation, independent of preview.
    before = {str(p.relative_to(setup.root)): (p.read_bytes(), p.stat().st_mtime_ns)
              for p in setup.root.rglob('*') if p.is_file()}
    def forbidden(*a, **kw):
        pytest.fail('dry run called a write boundary')
    setup.tracker.stranded_read = setup.tracker.release_stranded = forbidden
    setup.inbox.deliver_once = forbidden
    result = sweep(setup.root, setup.registry, setup.tracker, setup.panes, setup.inbox,
                   now=1810, dry_run=True)
    assert result == [('work-1', 'dry-run: would repool from worker (1800s/1800s); CAS gates still required')]
    after = {str(p.relative_to(setup.root)): (p.read_bytes(), p.stat().st_mtime_ns)
             for p in setup.root.rglob('*') if p.is_file()}
    assert before == after
    assert setup.row['assignee'] == 'worker'


@pytest.mark.parametrize('priority,threshold', [(1, 1800), (2, 14400)])
def test_inferred_absence_attention_uses_owner_priority_without_release(setup, priority, threshold):
    setup.row['priority'] = priority
    run(setup, 0)
    run(setup, threshold - 1)
    assert not setup.inbox.unread('admin')
    run(setup, threshold)
    assert len(setup.inbox.unread('admin')) == 1
    finding = json.loads((setup.root / 'stranded-work/attention.json').read_text())['work-1']
    assert finding['attention'] and not finding['release_due']


class _SlowInbox(FilesInbox):
    """The real inbox behind a fake clock and a transport that fails for some owners.

    `lost` never lands. `silent` lands, but neither its reply nor its read-back
    arrives until the owner is taken out of the set, which is the late proof.
    """

    def __init__(self, root, world):
        super().__init__(root)
        self.world = world

    def _owner(self, key):
        return self.world.owners.get(key)

    def deliver_once(self, to, body, key, frm=None):
        name = self.world.owners[key] = body.split(' owner ')[1].split()[0]
        self.world.sends.append((self.world.passes, name, key))
        self.world.clock[0] += self.world.send_s
        if name in self.world.lost:
            raise TimeoutError('send not acknowledged')
        message = super().deliver_once(to, body, key, frm=frm)
        if name in self.world.silent:
            raise TimeoutError('reply lost after the write')
        return message

    def find_delivery(self, to, key):
        name = self._owner(key)
        if name in self.world.lost | self.world.silent:
            self.world.reads.append((self.world.passes, name))
            self.world.clock[0] += self.world.read_s
            if self.world.killed == name:
                raise KeyboardInterrupt
            raise TimeoutError('read-back not answered')
        return super().find_delivery(to, key)


@pytest.fixture
def slow(setup, monkeypatch):
    """Real sweep, policy, ledgers and inbox; fake board, clock and transport.

    Every pass builds a new inbox and a new detector, so only disk state
    carries over, exactly as between two tend processes.
    """
    from shantytown.stranded_work import StrandedWork
    monkeypatch.setenv('SHANTY_STRANDED_WORK', 'release')
    monkeypatch.setattr('shantytown.stranded_adapter.checkpoint', lambda card: dict(
        worktree='/kept/' + card.name, branch='kept', head='0' * 40, checkpoint='kept'))
    world = SimpleNamespace(clock=[0.0], sends=[], reads=[], released=[], owners={}, passes=0,
                            lost=set(), silent=set(), killed=None, send_s=30.0, read_s=30.0,
                            store={}, root=setup.root, durations=[])
    monkeypatch.setitem(StrandedWork.tick.__kwdefaults__, 'clock', lambda: world.clock[0])

    def stop(*names):
        for name in names:
            setup.cards[name] = Agent(name, 'worker', reports_to='lead', pane=name, host='test-host')
            setup.states[name] = 'down'
            FilesStops(setup.root / 'stopped').record(name, 0)
            world.store[name + '-1'] = dict(id=name + '-1', assignee=name, status='open',
                                            priority=1, title='work', labels=[], revision=1)

    def release(row, comment, *, operator_stopped=False):
        world.released.append((world.passes, row['id']))
        world.store[row['id']].update(assignee='', revision=row['revision'] + 1)
        return 'released'

    def tend():
        world.passes += 1
        began = world.clock[0]
        try:
            return sweep(setup.root, setup.registry, setup.tracker, setup.panes,
                         _SlowInbox(setup.root / 'inbox', world), now=world.passes * 1800)
        finally:
            world.durations.append(world.clock[0] - began)

    setup.tracker.stranded_rows = lambda owners: [copy.deepcopy(r) for r in world.store.values()]
    setup.tracker.stranded_read = lambda identity: copy.deepcopy(world.store[identity])
    setup.tracker.release_stranded = release
    world.stop, world.tend, world.tracker = stop, tend, setup.tracker
    world.sent = lambda name: [p for p, n, _ in world.sends if n == name]
    return world


@pytest.mark.parametrize('read_s', [1.0, 29.0, 30.0, 31.0, 90.0])
def test_failing_read_backs_do_not_take_the_send_budget_from_a_third_owner(slow, read_s):
    """Two read-backs failing at 30s spent the shared 60s; c got no send in 12 passes."""
    slow.stop('a', 'b', 'c')
    slow.lost, slow.read_s = {'a', 'b'}, read_s
    for _ in range(12):
        slow.tend()
    assert slow.sent('c') == [2]
    assert slow.released == [(2, 'c-1')]
    # The bound holds for the life of the stop, and stuck owners reach it.
    assert len(slow.sent('a')) == len(slow.sent('b')) == 3
    assert len({key for _, name, key in slow.sends if name == 'a'}) == 1
    assert slow.store['a-1']['assignee'] == 'a' and slow.store['b-1']['assignee'] == 'b'


def _ledger(world):
    return json.loads((world.root / 'stranded-work/notice-intents.json').read_text())


def test_each_pass_is_bounded_while_every_boundary_is_slow(slow):
    """Separate budgets must not add up to an unbounded pass.

    60s of notice read-backs plus 60s of sends and releases; the call in
    flight when a budget runs out is allowed to finish.
    """
    slow.stop(*'abcdefgh')
    slow.lost = set('abcdefgh')
    slow.send_s = slow.read_s = 29.0
    for _ in range(20):
        slow.tend()
    assert max(slow.durations) == (3 + 3) * 29.0
    assert {name: len(slow.sent(name)) for name in 'abcdefgh'} == dict.fromkeys('abcdefgh', 3)
    assert not slow.released


def test_read_back_turns_rotate_and_no_turn_means_no_resend(slow):
    """Only two of four read-backs fit; the other two must be asked next pass."""
    slow.stop(*'abcd')
    slow.lost, slow.send_s = set('abcd'), 1.0
    for _ in range(5):
        slow.tend()
    assert slow.sends and [n for p, n in slow.reads if p == 2] == [n for p, n in slow.reads if p == 4]
    assert {n for p, n in slow.reads if p in (2, 3)} == set('abcd')
    # A resend happens only in a pass that first asked for that notice.
    assert all((p, name) in slow.reads for p, name, _ in slow.sends if p > 1)


@pytest.mark.parametrize('read_s', [29.0, 30.0])
def test_late_proof_releases_without_another_send(slow, read_s):
    """The notice landed and only its reply was lost; the proof arrives passes later."""
    slow.stop('a', 'b', 'c')
    slow.lost, slow.silent, slow.read_s = {'b'}, {'a'}, read_s
    for _ in range(6):
        slow.tend()
    assert len(slow.sent('a')) == 3 and slow.released == [(2, 'c-1')]
    slow.silent = set()
    slow.tend()
    assert slow.released == [(2, 'c-1'), (7, 'a-1')]
    slow.tend()
    assert len(slow.sent('a')) == 3
    from_a = [m for m in FilesInbox(slow.root / 'inbox').unread('admin') if ' owner a ' in m.body]
    assert len(from_a) == 1  # Three keyed sends, one message.
    assert slow.store['b-1']['assignee'] == 'b'


def test_proof_on_the_first_read_back_prevents_any_resend(slow):
    slow.stop('a')
    slow.silent = {'a'}
    slow.tend()
    slow.silent = set()
    slow.tend()
    assert slow.sent('a') == [1] and slow.released == [(2, 'a-1')]


def test_restart_during_a_read_back_keeps_the_count_and_the_rotation(slow):
    """A pass killed on one unanswered read-back must not restart on the same one."""
    slow.stop('a', 'b', 'c')
    slow.lost = {'a', 'b'}
    slow.tend()
    before = {entry['owner']: entry['attempts'] for entry in _ledger(slow).values()}
    first = min((marker, entry['owner']) for marker, entry in _ledger(slow).items())[1]
    slow.killed = first
    with pytest.raises(KeyboardInterrupt):
        slow.tend()
    assert {entry['owner']: entry['attempts'] for entry in _ledger(slow).values()} == before
    assert [n for p, n in slow.reads if p == 2] == [first]
    slow.killed = None
    for _ in range(10):
        slow.tend()
    assert [n for p, n in slow.reads if p == 3][0] == ({'a', 'b'} - {first}).pop()
    assert slow.sent('c') == [3] and slow.released == [(3, 'c-1')]
    assert len(slow.sent('a')) == len(slow.sent('b')) == 3


@pytest.mark.parametrize('name', ['attention.json', 'notice-intents.json', 'release-intents.json'])
@pytest.mark.parametrize('content', ['', '{broken'])
def test_unreadable_state_sends_and_releases_nothing(slow, name, content):
    slow.stop('a', 'c')
    slow.lost = {'a'}
    slow.tend()
    path = slow.root / 'stranded-work' / name
    path.write_text(content)
    sends = list(slow.sends)
    for _ in range(3):
        with pytest.raises(ValueError):
            slow.tend()
    assert slow.sends == sends and not slow.released
    assert path.read_text() == content  # Kept for a person, never reset.


def test_unanswered_release_reads_do_not_take_the_send_budget(slow):
    """Reads settling earlier releases ran first on the same 60s."""
    slow.stop('c')
    stuck = {f'm{i}:x-{i}': dict(owner=f'x{i}', item=f'x-{i}', outcome='unknown', comment='k')
             for i in range(4)}
    path = slow.root / 'stranded-work/release-intents.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(stuck))
    asked, answer = [], slow.tracker.stranded_read
    def read(identity):
        if identity.startswith('x-'):
            asked.append((slow.passes, identity))
            slow.clock[0] += 30.0
            raise TimeoutError('board not answered')
        return answer(identity)
    slow.tracker.stranded_read = read
    for _ in range(4):
        slow.tend()
    assert slow.sent('c') == [1] and slow.released == [(2, 'c-1')]
    assert asked == [(1, 'x-0'), (2, 'x-1'), (3, 'x-2'), (4, 'x-3')]
    journal = json.loads(path.read_text())
    assert all(journal[key]['outcome'] == 'unknown' for key in stuck)


def test_uncertain_notices_older_than_the_ledger_take_turns_too(tmp_path):
    """Without a ledger entry their turn was not recorded, so two could hold it forever.

    An inferred-down owner's notice is only read back, so no send adds the entry.
    """
    from contextlib import nullcontext
    from shantytown.stranded_work import StrandedWork
    rows = [dict(id=n + '-1', assignee=n, status='open', priority=1, title='work', labels=[],
                 revision=1) for n in 'abc']
    clock, asked = [0.0], []

    def tick(now):
        def confirm(to, body, marker):
            asked.append((now, body.split(' owner ')[1].split()[0]))
            clock[0] += 30.0
            return False

        def notify(*_):
            raise TimeoutError('not acknowledged')
        StrandedWork(tmp_path).tick(copy.deepcopy(rows), dict.fromkeys('abc'),
            observe=lambda *_: dict(state='down', generation='g', resume_at=None),
            recipient=lambda *_: 'admin', notify=notify, read=None, release=None,
            checkpoint=None, fence=lambda _: nullcontext(), now=now,
            operator_release_only=True, confirm=confirm, clock=lambda: clock[0])
    tick(0)
    tick(4000)  # Past the attention threshold: three first sends, all uncertain.
    (tmp_path / 'stranded-work/notice-intents.json').unlink()
    tick(5000)
    tick(6000)
    assert len(asked) == 4 and {name for _, name in asked} == set('abc')
