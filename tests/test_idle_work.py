import json
from unittest.mock import Mock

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


def test_refusal_notice_survives_withdrawal_and_failed_delivery(tmp_path):
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'checkpoint')
    requests.mark_refused('worker', 'dirty workspace')
    requests.withdraw_refused()
    notices = requests.refusal_notices()
    assert notices['worker']['refused']['reason'] == 'dirty workspace'
    # A failed send does not acknowledge the outbox; a later tick can retry.
    assert requests.refusal_notices() == notices
    requests.acknowledge_refusals(notices, ['worker'])
    assert requests.refusal_notices() == {}


def test_old_notice_ack_cannot_remove_a_new_refusal(tmp_path):
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'first')
    requests.mark_refused('worker', 'first blockage')
    requests.withdraw_refused()
    old = requests.refusal_notices()
    requests.request('worker', 'second')
    requests.mark_refused('worker', 'second blockage')
    requests.withdraw_refused()
    requests.acknowledge_refusals(old, ['worker'])
    assert requests.refusal_notices()['worker']['checkpoint'] == 'second'


def test_duration_page_fires_after_early_retry_page(tmp_path):
    push = Mock(return_value='admin')
    for now in (0, 300, 600, 2699):
        idle_work.observe(tmp_path, {'worker': 'item'}, None, None,
                          push=push, log=lambda _: None, now=now)
    assert push.call_count == 1
    idle_work.observe(tmp_path, {'worker': 'item'}, None, None,
                      push=push, log=lambda _: None, now=2700)
    assert push.call_count == 2


def test_tend_delivers_withdrawn_refusal_and_retries_failed_notice(tmp_path, monkeypatch):
    from shantytown import cli, notify
    from tests.test_cycle_refusal_backoff import _tend_world
    from tests.test_tend import _Args
    _tend_world(tmp_path, monkeypatch)
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'checkpoint')
    requests.mark_refused('worker', 'dirty workspace')
    deliver = Mock(return_value=None)
    real = notify.CycleBlockedNotifier
    monkeypatch.setattr(notify, 'CycleBlockedNotifier',
                        lambda *a: real(*a, push=deliver))
    cli._tend_once(_Args(tmp_path, backend='files'))
    assert 'worker' not in requests.pending()
    assert requests.refusal_notices()['worker']['refused']['reason'] == 'dirty workspace'
    deliver.return_value = 'worker'
    cli._tend_once(_Args(tmp_path, backend='files'))
    assert requests.refusal_notices() == {}
    assert 'dirty workspace' in deliver.call_args.args[-1]
    assert 'withdrawn' in deliver.call_args.args[-1]
