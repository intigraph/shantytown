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
    states = {'holder': NS(state='idle')}
    sent = []
    def sweep(at, jobs=()):
        return store.sweep(crew, states, [item], jobs,
                           lambda *args: sent.append(args), now=at)
    return store, tracker, states, sent, sweep


def test_replayed_wait_reaches_both_recipients_once(replay):
    store, tracker, states, sent, sweep = replay
    store.observe(tracker, 'holder', 'please apply !1614 on work-123',
                  target='target', now=0)
    assert sweep(0) == []
    assert sweep(899) == []
    assert len(sweep(10800)) == 2
    assert {r[0] for r in sent} == {'admin', 'lead'}
    assert all('idle 3h on work-123, waiting on target: apply !1614 since 00:00Z'
               in row[1] for row in sent)
    assert sweep(10801) == []
    assert sweep(14399) == []
    assert sweep(14400) == []
    assert len(sent) == 2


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
    assert len(sweep(4500)) == 2


def test_no_request_stalls_but_nonholder_cannot_create_handoff(replay):
    store, tracker, states, sent, sweep = replay
    store.observe(tracker, 'other', 'please merge work-123', target='target')
    sweep(0)
    assert len(sweep(900)) == 2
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
    crew = [Agent(name='holder', reports_to='lead'), Agent(name='admin', role='administrator')]
    active = [dict(id='work-123', assignee='holder', status='in_progress')]
    with pytest.raises(TimeoutError):
        store.sweep(crew, states, active, [], fail_lead, now=900)
    retry = []
    Handoffs(store.path.parent.parent).sweep(crew, states, active, [],
                                            lambda *args: retry.append(args), now=1000)
    assert retry == [delivered[-1]]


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


def test_distinct_global_keys_for_each_recipient(replay):
    _, _, _, sent, sweep = replay
    sweep(0)
    sweep(900)
    assert len({key for _, _, key in sent}) == 2


def test_legacy_pending_rekeys_only_on_proven_conflict(replay):
    store, _, states, _, sweep = replay
    sweep(0)
    sweep(900)
    with store.state() as data:
        key, recipients = next(iter(data['sent'].items()))
        old = key + ':900'
        recipients['lead'] = {'pending': {'body': 'original', 'key': old}}
    attempts = []
    def deliver(to, body, ident):
        attempts.append((to, body, ident))
        if len(attempts) == 2:
            raise RuntimeError('sd msg send failed: CONFLICT: delivery key is already bound to a different message')
        raise TimeoutError
    for now in (950, 1000):
        with pytest.raises(TimeoutError):
            store.sweep([Agent(name='holder', reports_to='lead'),
                         Agent(name='admin', role='administrator')], states,
                        [dict(id='work-123', assignee='holder', status='in_progress')],
                        [], deliver, now=now)
    assert attempts[:2] == [('lead', 'original', old)] * 2
    assert attempts[2][2] != old
    assert attempts[2][:2] == ('lead', 'original')
    assert sweep(1050) == [('lead', 'original')]
    assert replay[3][-1] == attempts[2]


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
    crew = [Agent(name='holder', reports_to='lead')]
    states = {'holder': NS(state='idle')}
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
    count(2)
    if backend == 'message-graph':
        assert len(tracker.sent) == 2
        assert tracker.list_calls == []
    assert len(box.raw.unread('lead')) == 2
    updated, = box.unread_selected('lead', [first.id])
    assert 'idle 24h on work-123, waiting on target: apply' in updated.body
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
    tick(29)
    assert box.unread('lead') == [ordinary]
    states.clear()
    tick(30)
    states['holder'] = NS(state='idle')
    tick(31)
    tick(32)
    assert box.unread('lead') == [ordinary]
