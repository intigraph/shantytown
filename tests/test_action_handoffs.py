from types import SimpleNamespace as NS

import pytest

from shantytown.action_handoffs import Handoffs, remedy
from shantytown.protocols import Agent


@pytest.fixture
def replay(tmp_path):
    store = Handoffs(tmp_path)
    item = dict(id='work-123', assignee='holder', status='in_progress')
    tracker = NS(get=lambda ident: NS(**item))
    crew = [Agent(name='holder', reports_to='lead'), Agent(name='target'),
            Agent(name='lead'), Agent(name='admin', role='administrator')]
    states = {'holder': NS(state='idle'), 'lead': NS(state='busy'),
              'admin': NS(state='busy')}
    sent = []
    def sweep(at, jobs=()):
        return store.sweep(crew, states, [item], jobs, mailbox.deliver,
                           now=at, unread=mailbox.unread)
    mailbox = sweep.mailbox = Mailbox(sent)
    return store, tracker, states, sent, sweep


class Mailbox:
    """Delivered ids stay unread until the recipient drains them."""

    def __init__(self, sent):
        self.sent, self.waiting = sent, set()

    def deliver(self, recipient, body, key):
        self.sent.append((recipient, body, key))
        ident = f'm{len(self.sent)}'
        self.waiting.add((recipient, ident))
        return ident

    def unread(self, recipient, ident):
        return (recipient, ident) in self.waiting

    def drain(self, recipient):
        self.waiting = {row for row in self.waiting if row[0] != recipient}


def test_replayed_wait_reaches_lead_then_escalates_to_admin(replay):
    store, tracker, states, sent, sweep = replay
    store.observe(tracker, 'holder', 'please apply !1614 on work-123',
                  target='target', now=0)
    assert sweep(0) == []
    assert sweep(899) == []
    assert len(sweep(10800)) == 1
    assert [r[0] for r in sent] == ['lead']
    assert 'idle 3h on work-123, waiting on target: apply !1614 since 00:00Z' in sent[0][1]
    assert sweep(10801) == []
    assert sweep(14399) == []
    # The lead has not read or acted on the first notice: escalate, once.
    assert [r[0] for r in sweep(14400)] == ['admin']
    assert sweep(14500) == []
    with store.state() as data:
        assert data['undeliverable']['lead']['reason'] == 'undrained'
    sweep.mailbox.drain('lead')
    assert [r[0] for r in sweep(14600)] == ['lead']


def test_live_ephemeral_job_prevents_stall(replay):
    store, tracker, states, sent, sweep = replay
    sweep(0)
    assert sweep(3600, [dict(item='work-123')]) == []
    assert sweep(3601, [dict(item='other-1', spawned_by='holder')]) == []
    assert sent == []


def test_target_comment_resolves_and_repeated_request_retains_age(replay):
    store, tracker, states, sent, sweep = replay
    for now in (0, 100):
        store.observe(tracker, 'holder', '@target: review work-123',
                      item='work-123', comment=True, names=['target'], now=now)
    with store.state() as data:
        assert len(data['pending']) == 1
        assert next(iter(data['pending'].values()))['since'] == 0
    store.observe(tracker, 'other', 'progress', item='work-123', comment=True)
    with store.state() as data:
        assert data['pending']
    store.observe(tracker, 'target', 'review complete', item='work-123', comment=True)
    with store.state() as data:
        assert not data['pending']


@pytest.mark.parametrize('body', ['applied work-123', 'merged work-123',
                                  'reviewed work-123', 'built work-123',
                                  'apply announce work-123'])
def test_action_announcement_resolves(replay, body):
    store, tracker, *_ = replay
    store.observe(tracker, 'holder', 'please build work-123', target='target')
    store.observe(tracker, 'target', body, target='holder')
    with store.state() as data:
        assert not data['pending']


def test_busy_or_unknown_pane_cannot_inherit_idle_time(replay):
    store, tracker, states, sent, sweep = replay
    sweep(0)
    states['holder'].state = 'busy'
    assert sweep(900) == []
    states['holder'].state = 'idle'
    assert sweep(3600) == []
    assert len(sweep(4500)) == 1


def test_no_request_stalls_but_nonholder_cannot_create_handoff(replay):
    store, tracker, states, sent, sweep = replay
    store.observe(tracker, 'other', 'please merge work-123', target='target')
    sweep(0)
    assert len(sweep(900)) == 1
    assert all('no open handoff and no live job' in s[1] for s in sent)


def test_close_resolves_for_any_actor(replay):
    store, tracker, *_ = replay
    store.observe(tracker, 'holder', 'please merge work-123', target='target')
    store.observe(tracker, 'closer', '', item='work-123', closed=True)
    with store.state() as data:
        assert not data['pending']


def test_remedy_requires_exact_binding():
    row = dict(action='merge', reference='!42', item='work-123')
    assert remedy(row, {}) == ''
    assert remedy(row, dict(repo='org/project', head='a' * 40)) == (
        '; st agent spawn --ephemeral --job merge --item work-123 '
        '--repo org/project --pr 42 --head ' + 'a' * 40)


def test_partial_delivery_retries_exact_payload_after_restart(replay):
    store, tracker, states, sent, sweep = replay
    sweep(0)
    delivered = []
    def fail_lead(recipient, body, key):
        delivered.append((recipient, body, key))
        if recipient == 'lead':
            raise TimeoutError('receipt unknown')
    crew = [Agent(name='holder', reports_to='lead'), Agent(name='lead'),
            Agent(name='admin', role='administrator')]
    active = [dict(id='work-123', assignee='holder', status='in_progress')]
    with pytest.raises(TimeoutError):
        store.sweep(crew, states, active, [], fail_lead, now=900)
    retry = []
    states.pop('lead')  # an ambiguous send is retried even once the lead goes offline
    Handoffs(store.path.parent.parent).sweep(crew, states, active, [],
                                            lambda *args: retry.append(args), now=1000)
    assert retry == [delivered[-1]]
    assert Handoffs(store.path.parent.parent).sweep(
        crew, states, active, [], lambda *args: retry.append(args), now=1100) == []


def test_work_comment_and_close_observe_successful_commands(tmp_path, monkeypatch):
    from argparse import Namespace
    from shantytown import work_item
    from shantytown.files import FilesRegistry, FilesTracker
    FilesRegistry(tmp_path / 'crew').set(Agent(name='target'))
    tracker = FilesTracker(tmp_path / 'items')
    item = tracker.create('fixture', assignee='holder')
    body = tmp_path / 'body.txt'
    body.write_text('@target: please review this')
    monkeypatch.setenv('SHANTY_AGENT', 'holder')
    args = Namespace(root=tmp_path, item=item.id, item_action='comment',
                     dry_run=False, file=body)
    work_item.command(args, tracker)
    with Handoffs(tmp_path).state() as data:
        assert len(data['pending']) == 1
    args.item_action = 'close'
    args.reason_file = body
    work_item.command(args, tracker)
    with Handoffs(tmp_path).state() as data:
        assert not data['pending']


def test_successful_inbox_send_records_but_refusal_and_dry_run_do_not(tmp_path, monkeypatch):
    from shantytown import cli
    from argparse import Namespace
    tracker = NS(get=lambda ident: NS(assignee='holder', status='in_progress'))
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    monkeypatch.setattr(cli, '_me', lambda a: 'holder')
    args = Namespace(root=tmp_path, message=['please review work-123'],
                     agent='target', dry_run=False)
    monkeypatch.setattr(cli, '_send_or_read_inbox', lambda a: cli.REFUSED)
    cli._cmd_inbox(args)
    assert not Handoffs(tmp_path).path.exists()
    monkeypatch.setattr(cli, '_send_or_read_inbox', lambda a: cli.OK)
    args.dry_run = True
    cli._cmd_inbox(args)
    assert not Handoffs(tmp_path).path.exists()
    args.dry_run = False
    cli._cmd_inbox(args)
    with Handoffs(tmp_path).state() as data:
        assert len(data['pending']) == 1


def test_review_request_supplies_exact_command_from_url(replay):
    store, tracker, states, sent, sweep = replay
    store.observe(tracker, 'holder',
                  'please review work-123 https://github.com/org/project/pull/42',
                  target='target', now=0)
    sweep(0)
    sweep(900)
    assert all('st agent spawn --ephemeral --job review --item work-123 '
               '--repo org/project --pr 42' in row[1] for row in sent)


def test_negated_action_cannot_create_request(replay):
    store, tracker, *_ = replay
    store.observe(tracker, 'holder', 'do not apply work-123', target='target')
    with store.state() as data:
        assert not data['pending']


def test_each_generation_has_its_own_key(replay):
    _, _, _, sent, sweep = replay
    sweep(0)
    sweep(900)
    sweep.mailbox.drain('lead')
    sweep(4500)
    assert [r[0] for r in sent] == ['lead', 'lead']
    assert len({key for _, _, key in sent}) == 2


def test_retired_fanout_receipts_are_dropped_not_resent(replay):
    store, _, _, sent, sweep = replay
    with store.state() as data:
        data['sent'] = {'["holder", "work-123", 0]': {'admin': {
            'pending': {'body': 'original', 'key': 'old'}}}}
    sweep(0)
    assert sweep(900) == [('lead', sent[0][1])]
    assert all(row[0] != 'admin' for row in sent)
    with store.state() as data:
        assert 'sent' not in data


def crew_of(count, *, lead='lead'):
    crew = [Agent(name=f'w{n}', reports_to=lead) for n in range(count)]
    crew += [Agent(name='lead'), Agent(name='admin', role='administrator'),
             Agent(name='hammond', role='administrator')]
    active = [dict(id=f'work-{n}', assignee=f'w{n}', status='in_progress')
              for n in range(count)]
    states = {a.name: NS(state='idle' if a.name.startswith('w') else 'busy') for a in crew}
    return crew, active, states


def test_twenty_idle_pairs_under_one_lead_send_one_notice_to_the_lead(tmp_path):
    crew, active, states = crew_of(20)
    store, mailbox = Handoffs(tmp_path), Mailbox([])
    store.sweep(crew, states, active, [], mailbox.deliver, now=0, unread=mailbox.unread)
    rows = store.sweep(crew, states, active, [], mailbox.deliver, now=900,
                       unread=mailbox.unread)
    assert [r[0] for r in rows] == ['lead']
    assert [r[0] for r in mailbox.sent] == ['lead']
    body = rows[0][1]
    assert body.startswith('STALL digest, 20 stalled: w0 idle 15m on work-0')
    assert len(body.encode()) <= 480 and 'more' in body.rsplit(' | ', 1)[-1]


def test_repeat_sweep_supersedes_only_a_read_notice(tmp_path):
    crew, active, states = crew_of(3)
    store, mailbox = Handoffs(tmp_path), Mailbox([])
    def sweep(at):
        return store.sweep(crew, states, active, [], mailbox.deliver, now=at,
                           unread=mailbox.unread)
    sweep(0)
    assert len(sweep(900)) == 1
    assert sweep(1800) == []
    assert sweep(4500) == []  # still unread: the inbox is not being drained
    with store.state() as data:
        assert data['undeliverable']['lead']['reason'] == 'undrained'
        assert data['digest']['lead']['generation'] == 1
    mailbox.drain('lead')
    assert len(sweep(4600)) == 1
    with store.state() as data:
        assert data['digest']['lead']['generation'] == 2
        assert 'lead' not in data['undeliverable']
    assert len(mailbox.sent) == 2


@pytest.mark.parametrize('lead_state', [None, 'auth-dead', 'wedged', '?'])
def test_offline_lead_gets_no_send(tmp_path, lead_state):
    crew, active, states = crew_of(2)
    if lead_state is None:
        states.pop('lead')
    else:
        states['lead'] = NS(state=lead_state)
    store, mailbox = Handoffs(tmp_path), Mailbox([])
    for at in (0, 900, 4500):
        assert store.sweep(crew, states, active, [], mailbox.deliver, now=at,
                           unread=mailbox.unread) == []
    assert mailbox.sent == []
    with store.state() as data:
        assert data['undeliverable']['lead'] == {'at': 4500, 'reason': 'offline', 'stalls': 2}


def test_unreadable_inbox_is_not_treated_as_drained(tmp_path):
    crew, active, states = crew_of(1)
    store, mailbox = Handoffs(tmp_path), Mailbox([])
    def broken(recipient, ident):
        raise TimeoutError('count timed out')
    store.sweep(crew, states, active, [], mailbox.deliver, now=0, unread=broken)
    assert len(store.sweep(crew, states, active, [], mailbox.deliver, now=900,
                           unread=broken)) == 1
    assert store.sweep(crew, states, active, [], mailbox.deliver, now=4500,
                       unread=broken) == []
    with store.state() as data:
        assert data['undeliverable']['lead']['reason'] == 'unknown'


@pytest.mark.parametrize('lead', [None, 'departed'])
def test_agent_without_lead_goes_to_admins_once(tmp_path, lead):
    crew, active, states = crew_of(1, lead=lead)
    store, mailbox = Handoffs(tmp_path), Mailbox([])
    for at in (0, 900, 1800, 4500, 8100):
        store.sweep(crew, states, active, [], mailbox.deliver, now=at,
                    unread=mailbox.unread)
    assert sorted(r[0] for r in mailbox.sent) == ['admin', 'hammond']


def test_tend_sweep_reads_the_named_receipt(tmp_path, monkeypatch):
    from shantytown import action_handoffs, ephemeral, notify
    from shantytown.inbox import FilesInbox
    crew, active, states = crew_of(1)
    monkeypatch.setattr(notify, 'agent_states', lambda *args: states)
    monkeypatch.setattr(ephemeral, 'live', lambda root: [])
    box = FilesInbox(tmp_path / 'box')
    def run(at):
        monkeypatch.setattr(action_handoffs.time, 'time', lambda: at)
        return action_handoffs.tend_sweep(tmp_path, crew, None, None, NS(),
                                          lambda: active, lambda: box)
    run(0)
    assert [r[0] for r in run(900)] == ['lead']
    assert run(4500) == []
    box.mark_read('lead', [m.id for m in box.unread('lead')])
    assert [r[0] for r in run(4600)] == ['lead']
    assert len(box.unread('lead')) == 1


@pytest.mark.parametrize('backend', ['files', 'message-graph'])
def test_tend_updates_one_receipt_and_retires_only_that_stall(tmp_path, monkeypatch, capsys, backend):
    from shantytown import action_handoffs, cli, ephemeral, notify

    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path))
    args = NS(root=tmp_path, backend='files', count=True)
    if backend == 'message-graph':
        from test_message_graph_inbox import _box
        raw, tracker = _box()

        def counted(to):
            rows = [m for m in tracker.msgs if m['to'] == to and m['read_at'] is None]
            return dict(messages=rows, total=len(rows), has_more=False)

        tracker.message_inbox = counted
        monkeypatch.setattr(cli, '_raw_inbox', lambda *_: raw)
    box = cli._inbox(args)
    crew = [Agent(name='holder', reports_to='lead'), Agent(name='lead')]
    states = {'holder': NS(state='idle'), 'lead': NS(state='busy')}
    active = [dict(id='work-123', assignee='holder', status='in_progress')]
    monkeypatch.setattr(notify, 'agent_states', lambda *_: states)
    monkeypatch.setattr(ephemeral, 'live', lambda _: [])

    def tick(hour):
        monkeypatch.setattr(action_handoffs, 'time', NS(time=lambda: hour * 3600))
        return action_handoffs.tend_sweep(tmp_path, crew, None, None, NS(),
                                          lambda: active, lambda: box)

    def count(expected):
        assert cli._inbox_read(args, 'lead') == cli.OK
        assert capsys.readouterr().out.strip() == str(expected)

    tick(0)
    count(0)
    assert len(tick(1)) == 1
    first, = box.raw.unread('lead')
    for hour in range(2, 7):
        assert tick(hour) == []
    count(1)
    total, rows = box.unread_view('lead')
    assert total == len(rows) == 1
    assert rows[0].id == first.id
    assert 'idle 6h on work-123' in rows[0].body
    assert 'last seen 1970-01-01 06:00:00Z, ticks 6' in rows[0].body
    Handoffs(tmp_path).observe(NS(get=lambda _: NS(**active[0])), 'holder',
                               'please apply work-123', target='target', now=22000)
    active.append(dict(active[0], id='work-456'))
    for hour in range(7, 25):
        tick(hour)
    count(1)
    if backend == 'message-graph':
        assert len(tracker.sent) == 1
        assert tracker.list_calls == []
    assert len(box.raw.unread('lead')) == 1
    updated, = box.unread_selected('lead', [first.id])
    assert 'idle 24h on work-123, waiting on target: apply' in updated.body
    assert 'work-456' in updated.body
    assert 'ticks 24' in updated.body
    active.pop()
    tick(25)
    count(1)
    ordinary = box.deliver('lead', 'ordinary mail')
    states['holder'].state = 'busy'
    tick(26)
    assert box.unread('lead') == [ordinary]
    assert box.get_message('lead', first.id).read
    states['holder'].state = 'idle'
    tick(27)
    tick(28)
    new, = [m for m in box.unread('lead') if m.id != ordinary.id]
    assert new.id != first.id
    box.mark_read('lead', [new.id])
    del states['holder']
    tick(29)
    states['holder'] = NS(state='idle')
    tick(30)
    assert box.unread('lead') == [ordinary]
    assert len(tick(31)) == 1


def test_apply_handoff_refreshes_scope_and_preserves_wait(replay):
    store, tracker, _, sent, sweep = replay
    scope = f"--repo org/my-project --ref {'a' * 40} --limit web-east --tags app,assets"
    for at, suffix in [(0, scope.replace('web', 'old')), (600, scope)]:
        store.observe(tracker, 'holder', f'please apply work-123 {suffix}',
                      target='target', now=at)
        sweep(at)
    sweep(900)
    with store.state() as data:
        assert len(data['pending']) == 1
    assert sent[0][1].endswith(
        f'since 00:00Z; st agent spawn --ephemeral --job apply --item work-123 {scope}')


@pytest.mark.parametrize('scope', [
    '--limit web --tags app',
    '--limit all --tags app',
    '--limit web --tags app --tags other',
    '--limit web --tags app;ignored',
    '--limit web --tags ' + ','.join(['x' * 100] * 4),
])
def test_apply_notice_omits_incomplete_unsafe_or_oversized_command(replay, scope):
    store, tracker, _, sent, sweep = replay
    ref = '--head' if scope == '--limit web --tags app' else '--ref'
    store.observe(tracker, 'holder',
                  f"apply work-123 --repo org/project {ref} {'a' * 40} {scope}",
                  target='target', now=0)
    sweep(0)
    sweep(900)
    assert 'waiting on target: apply' in sent[0][1]
    assert 'spawn' not in sent[0][1]


def test_build_task_needs_repository():
    row = dict(action='build', item='work-123')
    assert remedy(row, {}) == ''
    assert remedy(row, dict(repo='org/project')) == (
        '; st agent spawn --ephemeral --job task --item work-123 --repo org/project')


def test_apply_scope_is_not_shared_across_items(replay):
    store, tracker, _, sent, sweep = replay
    store.observe(tracker, 'holder',
                  f"apply work-123 work-456 --repo org/project --ref {'a' * 40} --limit web --tags app",
                  target='target', now=0)
    sweep(0)
    sweep(900)
    assert 'waiting on target: apply' in sent[0][1]
    assert 'spawn' not in sent[0][1]


@pytest.mark.parametrize('actor,peer,removed', [
    ('holder', 'target', True), ('target', 'holder', True),
    ('other', 'target', False), ('holder', 'other', False),
])
def test_withdrawal_requires_the_two_participants(replay, actor, peer, removed):
    store, tracker, *_ = replay
    store.observe(tracker, 'holder', 'review work-123', target='target')
    store.observe(tracker, actor, 'withdrawn work-123', target=peer)
    with store.state() as data:
        assert (not data['pending']) == removed


@pytest.fixture
def due_waits(tmp_path, monkeypatch):
    from shantytown import action_handoffs, ephemeral, notify
    from shantytown.inbox import FilesInbox

    crew, active, states = crew_of(1)
    box = FilesInbox(tmp_path / 'box')
    monkeypatch.setattr(notify, 'agent_states', lambda *args: states)
    monkeypatch.setattr(ephemeral, 'live', lambda root: [])
    store = Handoffs(tmp_path)
    scenario = NS(active=active, reads=[], pulls=[], closed=False, state='open',
                  store=store, states=states, box=box)

    def statuses(ids, *, batch_size):
        scenario.reads.append(ids)
        if scenario.closed is None:
            raise TimeoutError
        return NS(exact=lambda: dict.fromkeys(ids, scenario.closed))

    def pull(repo, number):
        scenario.pulls.append((repo, number))
        if scenario.state is None:
            raise TimeoutError
        return dict(number=number, base=dict(repo=dict(full_name=repo)),
                    state=scenario.state, merged=scenario.state == 'merged')

    tracker = NS(closed_statuses=statuses, get=lambda _: NS(**active[0]))

    def add(ident, number=12, target='target', now=0):
        store.observe(tracker, 'w0', f'review #{number} {ident}', target=target, now=now)

    def tick(now):
        monkeypatch.setattr(action_handoffs, 'time', NS(time=lambda: now))
        return action_handoffs.tend_sweep(tmp_path, crew, None, None, tracker,
                                          lambda: active, lambda: box, pull=pull)

    active[0]['labels'] = ['repo:org/project']
    scenario.tick, scenario.add = tick, add
    add('work-0')
    assert tick(0) == []
    return scenario


def test_closed_elsewhere_disappears_from_active_and_ledger(due_waits):
    case = due_waits
    case.closed = True
    case.active.clear()
    assert case.tick(900) == []
    assert case.reads == [['work-0']] and not case.pulls
    with case.store.state() as data:
        assert not data['pending']


@pytest.mark.parametrize('state', ['closed', 'merged'])
def test_terminal_pull_drops_old_row_without_notice(due_waits, state):
    case = due_waits
    case.state = state
    assert case.tick(900) == []
    assert case.pulls == [('org/project', 12)]
    with case.store.state() as data:
        assert not data['pending']


@pytest.mark.parametrize('failed', ['tracker', 'forge', 'neither'])
def test_open_or_unknown_wait_survives_until_next_notice(due_waits, failed):
    case = due_waits
    if failed == 'tracker':
        case.closed = None
    if failed == 'forge':
        case.state = None
    [(recipient, body)] = case.tick(900)
    assert recipient == 'lead' and 'waiting on target: review #12' in body
    assert ('UNKNOWN' in body) == (failed != 'neither')
    assert case.tick(901) == []
    assert case.tick(4500) == []  # Still unread.
    assert case.reads == [['work-0']]
    assert len(case.pulls) == (failed != 'tracker')
    with case.store.state() as data:
        assert len(data['pending']) == 1
    case.box.mark_read('lead', [m.id for m in case.box.unread('lead')])
    assert len(case.tick(4501)) == 1
    assert len(case.reads) == 2


def test_escalation_rechecks_pull_before_lead_interval_expires(due_waits):
    case = due_waits
    [(recipient, body)] = case.tick(195 * 60)
    assert recipient == 'lead' and 'review #12' in body
    case.state = 'merged'
    assert case.tick(210 * 60) == []
    assert len(case.pulls) == 1
    assert case.tick(240 * 60) == []
    assert case.pulls == [('org/project', 12)] * 2
    with case.store.state() as data:
        assert not data['pending']


def test_closing_old_pull_preserves_grace_for_surviving_wait(due_waits):
    case = due_waits
    case.add('work-0', number=13, target='other', now=840)
    case.state = 'closed'
    assert case.tick(900) == []
    assert case.pulls == [('org/project', 12)]
    case.state = 'open'
    assert case.tick(1739) == []
    [(recipient, body)] = case.tick(1740)
    assert recipient == 'lead' and 'waiting on other: review #13' in body
    assert case.pulls == [('org/project', 12), ('org/project', 13)]


def test_thirty_waits_cost_nothing_until_due_then_share_reads(due_waits):
    case = due_waits
    for n in range(1, 30):
        ident = f'work-{n}'
        case.active.append(dict(case.active[0], id=ident))
        case.add(ident)
    assert case.tick(899) == []
    assert not case.reads and not case.pulls
    case.states['lead'].state = 'offline'
    for at in (900, 901):
        assert case.tick(at) == []
    assert not case.reads and not case.pulls
    case.states['lead'].state = 'busy'
    assert len(case.tick(902)) == 1
    assert case.reads == [sorted(item['id'] for item in case.active)]
    assert case.pulls == [('org/project', 12)]


def test_new_wait_does_not_inherit_holder_idle_age(due_waits):
    case = due_waits
    with case.store.state() as data:
        next(iter(data['pending'].values()))['since'] = 800
    assert case.tick(900) == []
    assert not case.reads and not case.pulls
    assert len(case.tick(1700)) == 1


def test_missing_repository_cannot_close_by_number_alone(due_waits):
    case = due_waits
    case.active[0]['labels'] = ['repo:org/one', 'repo:org/two']
    case.state = 'closed'
    assert 'UNKNOWN' in case.tick(900)[0][1]
    assert not case.pulls


def test_local_status_map_distinguishes_closed_and_unreadable(tmp_path):
    from shantytown.files import FilesTracker
    tracker = FilesTracker(tmp_path)
    item = tracker.create('fixture')
    tracker.update(item.id, status='closed')
    from shantytown.action_handoffs import handoff_statuses
    assert handoff_statuses(tracker, [item.id, 'missing']).exact() == {
        item.id: True, 'missing': None}
