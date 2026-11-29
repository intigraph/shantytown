import json
from unittest.mock import Mock

import pytest

from shantytown import cycle, idle_work


def test_withdraw_preserves_reason_and_new_requests(tmp_path):
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'saved work')
    requests.mark_refused('worker', 'custody refused')
    requests.request('other', 'keep pending')
    assert set(requests.withdraw_refused()) == {'worker'}
    assert set(requests.pending()) == {'other'}
    assert requests.withdraw_refused() == {}
    row = json.loads((tmp_path / 'notify/cycle-refusals.jsonl').read_text())
    assert row['request']['refused']['reason'] == 'custody refused'
    requests.request('worker', 'new request')
    assert requests.withdraw_refused() == {}
    assert 'worker' in requests.pending()


def test_idle_page_retry_and_metric_reset(tmp_path):
    push = Mock(return_value=None)
    def tick(now, heads=None):
        idle_work.observe(tmp_path, {'worker': 'item'} if heads is None else heads,
                          None, None, push=push, log=lambda _: None, now=now)
    tick(0)
    tick(600)
    assert not push.called
    tick(901)
    assert push.call_count == 1
    assert 'shantytown_crew_idle_ready_over_15m 1' in idle_work.metrics(tmp_path, now=902)
    tick(1200)
    assert push.call_count == 2  # failed page is retried
    push.return_value = 'admin'
    tick(1500)
    tick(1800)
    assert push.call_count == 3
    tick(1900, {})
    assert 'shantytown_crew_idle_ready_over_15m 0' in idle_work.metrics(tmp_path, now=1901)
    assert idle_work.metrics(tmp_path, now=3000) == ''


def test_feedback_footer_requires_all_options_and_bounded_tail():
    footer = '1 to review · 2 to send · 0 to dismiss'
    assert idle_work.feedback_panel(footer)
    assert not idle_work.feedback_panel('1 to approve · 0 to dismiss')
    assert not idle_work.feedback_panel(footer + '\n' * 10 + 'working')


def test_tmux_feedback_rechecks_before_sending(monkeypatch):
    from shantytown.tmux import Tmux
    panes = Tmux()
    monkeypatch.setattr(panes, '_refuse_in_mode', lambda _: None)
    monkeypatch.setattr(panes, 'capture', lambda *a, **k: 'busy')
    run = Mock()
    monkeypatch.setattr('shantytown.tmux.subprocess.run', run)
    assert not panes.dismiss_feedback('pane')
    run.assert_not_called()
    monkeypatch.setattr(panes, 'capture', lambda *a, **k:
                        '1 to review · 2 to send · 0 to dismiss')
    monkeypatch.setattr('shantytown.tmux._journal_send', lambda *a: None)
    assert panes.dismiss_feedback('pane')
    assert run.call_args.args[0][-1] == '0'


def test_refused_request_is_withdrawn_and_worker_fed_in_one_tend_tick(tmp_path, monkeypatch):
    from shantytown import cli, feed_check, input_box, notify
    from tests.test_cycle_refusal_backoff import _tend_world
    from tests.test_tend import _Args
    from types import SimpleNamespace
    _tend_world(tmp_path, monkeypatch)
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'checkpoint')
    requests.mark_refused('worker', 'custody refused')
    monkeypatch.setattr(feed_check, 'free_feedable_workers', lambda *a, **k: ['worker'])
    monkeypatch.setattr(feed_check, 'bd_claim', lambda *a, **k: None)
    real = notify.IdleFleetAlerter
    seen = []
    def alerter(root, reg, panes, runtime, **kwargs):
        assert 'worker' not in requests.pending()
        def deliver(reg, panes, who, message):
            seen.append((who, message))
            return who
        monkeypatch.setattr(notify, 'push_to_own_pane', deliver)
        return real(root, reg, panes, runtime,
                    bd_ready=lambda: [dict(id='work', assignee='worker')],
                    bd_in_progress=lambda _: [], context_k=lambda _: None,
                    input_preflight=lambda _: SimpleNamespace(verdict=input_box.EMPTY, detail=''),
                    turn_receipts=lambda: set())
    monkeypatch.setattr(notify, 'IdleFleetAlerter', alerter)
    cli._tend_once(_Args(tmp_path, backend='files'))
    assert any(who == 'worker' and 'HAUL' in message for who, message in seen)
    assert 'worker' not in requests.pending()


def test_archive_failure_keeps_pending_evidence(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'checkpoint')
    requests.mark_refused('worker', 'refused')
    (tmp_path / 'notify/cycle-refusals.jsonl').mkdir()
    import pytest
    with pytest.raises(OSError):
        requests.withdraw_refused()
    assert requests.pending()['worker']['refused']['reason'] == 'refused'


@pytest.mark.parametrize('refuse_during_tick', [False, True])
def test_tend_delivers_withdrawn_refusal_and_retries_failed_delivery(
        tmp_path, monkeypatch, refuse_during_tick):
    from types import SimpleNamespace
    from shantytown import cli, notify
    from tests.test_cycle_refusal_backoff import _tend_world
    from tests.test_tend import _Args
    _tend_world(tmp_path, monkeypatch)
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'checkpoint')

    def refuse(*_args):
        requests.mark_refused('worker', 'work would be lost',
                              [SimpleNamespace(path='/work/dirty')])
        return cli.REFUSED

    if refuse_during_tick:
        monkeypatch.setattr(cli, '_serve_cycle_request', refuse)
    else:
        refuse()
    push = Mock(return_value=None)
    real = notify.CycleBlockedNotifier
    monkeypatch.setattr(notify, 'CycleBlockedNotifier',
                        lambda *a: real(*a, push=push))
    cli._tend_once(_Args(tmp_path, backend='files'))
    assert 'worker' not in requests.pending()
    assert push.call_count == 1
    message = push.call_args.args[-1]
    assert '/work/dirty' in message and 'work would be lost' in message
    assert 'withdrawn' in message and 'st agent cycle --self' in message
    assert 'st repo push' in message
    push.return_value = 'worker'
    cli._tend_once(_Args(tmp_path, backend='files'))
    assert push.call_count == 2  # retry survives withdrawal and a new notifier
    cli._tend_once(_Args(tmp_path, backend='files'))
    assert push.call_count == 2  # acknowledged delivery is not repeated


def test_outbox_failure_keeps_refused_request(tmp_path):
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'checkpoint')
    requests.mark_refused('worker', 'refused')
    (tmp_path / 'notify/cycle-refusal-outbox.json').write_text('broken JSON')
    with pytest.raises(ValueError):
        requests.withdraw_refused()
    assert requests.pending()['worker']['refused']['reason'] == 'refused'


def test_new_refusal_does_not_replace_undelivered_evidence(tmp_path):
    from shantytown import notify
    requests = cycle.Requests(tmp_path)
    for checkpoint in ('first', 'second'):
        requests.request('worker', checkpoint)
        requests.mark_refused('worker', 'same reason')
        requests.withdraw_refused()
    assert len(requests.refusal_notifications()) == 2
    requests.request('worker', 'third')
    push = Mock(return_value='worker')
    notifier = notify.CycleBlockedNotifier(tmp_path, None, None, push=push)
    assert notifier.deliver_withdrawn(requests) == ['worker']
    assert len(requests.refusal_notifications()) == 1
    assert requests.pending()['worker']['checkpoint'] == 'third'
    assert push.call_count == 1
    assert 'same reason' in push.call_args.args[-1]


def test_tend_rate_limits_repeated_terminal_notice_without_losing_it(tmp_path,monkeypatch):
    import time
    from types import SimpleNamespace
    from shantytown import cli
    from tests.test_tend import _Args,_Panes,_roster
    from shantytown import notify
    _roster(tmp_path,{'worker':{'role':'worker','pane':'p-worker'}})
    monkeypatch.setattr(cli,'Tmux',lambda *a,**kw:_Panes(live={'p-worker'}))
    now=[time.time()]
    monkeypatch.setattr(notify.time,'time',lambda:now[0])
    requests=cycle.Requests(tmp_path)
    push=Mock(return_value='worker');real=notify.CycleBlockedNotifier
    monkeypatch.setattr(notify,'CycleBlockedNotifier',lambda *a:real(*a,push=push))
    def refuse(checkpoint):
        requests.request('worker',checkpoint)
        requests.mark_refused('worker','dirty workspace',[SimpleNamespace(path='/work/dirty')])
    refuse('first');cli._tend_once(_Args(tmp_path,backend='files'))
    assert push.call_count==1 and not requests.pending()
    now[0]+=1
    refuse('second');cli._tend_once(_Args(tmp_path,backend='files'))
    assert push.call_count==1 and len(requests.refusal_notifications())==1
    now[0]+=1798
    cli._tend_once(_Args(tmp_path,backend='files'))
    assert push.call_count==1
    now[0]+=1
    cli._tend_once(_Args(tmp_path,backend='files'))
    assert push.call_count==2 and requests.refusal_notifications()=={}
    assert "git -C /work/dirty status" in push.call_args.args[-1]


def test_unknown_fetch_retries_on_next_natural_tend_tick(tmp_path,monkeypatch):
    import subprocess
    from shantytown import cli
    from tests.test_tend import _Args,_Panes,_roster
    _roster(tmp_path,{'worker':{'role':'worker','pane':'p-worker'}})
    monkeypatch.setattr(cli,'Tmux',lambda *a,**kw:_Panes(live={'p-worker'}))
    requests=cycle.Requests(tmp_path);requests.request('worker','checkpoint')
    calls=[]
    def timeout(*a,**kw):
        calls.append(1);raise subprocess.TimeoutExpired(['git','fetch'],.2)
    monkeypatch.setattr(cli,'_agent_trees',timeout)
    for expected in (1,2):
        cli._tend_once(_Args(tmp_path,backend='files'))
        assert len(calls)==expected
        record=requests.pending()['worker']
        assert record['refused'] is None
        assert record['observation']['kind']=='unknown'
        assert requests.refusal_notifications()=={}


def test_real_refusal_remains_distinct_and_terminal(tmp_path):
    requests=cycle.Requests(tmp_path);requests.request('worker','checkpoint')
    requests.mark_refused('worker','explicit policy refusal')
    assert requests.pending()['worker']['refused']['kind']=='refused'
    assert requests.withdraw_refused()['worker']['checkpoint']=='checkpoint'
    assert requests.pending()=={}
