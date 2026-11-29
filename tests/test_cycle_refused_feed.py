"""aegis-awy: refusal ends the attempt, never the owner's ready-work feed."""
from types import SimpleNamespace
from shantytown import cli, cycle, feed_check


def test_refused_request_is_withdrawn_but_checkpoint_survives_for_retry(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    requests.request('worker', 'mid task; exact next step', 'item')
    request = requests.pending()['worker']
    def refuse(args):
        requests.mark_refused('worker', 'dirty workspace')
        return cli.REFUSED
    monkeypatch.setattr(cli, '_cmd_cycle', refuse)
    assert cli._serve_cycle_request(SimpleNamespace(root=tmp_path), 'worker', request) == cli.REFUSED
    assert 'worker' not in requests.pending()
    assert requests.retryable()['worker']['checkpoint'] == request['checkpoint']
    assert feed_check.haul_hold_reason(tmp_path, 'worker') == ''


def test_retry_cancel_and_new_checkpoint_cannot_resurrect_old_request(tmp_path):
    r = cycle.Requests(tmp_path)
    r.request('worker', 'first')
    r.mark_refused('worker', 'dirty')
    r.withdraw_refused()
    old = r.retryable()['worker']
    r.clear('worker')
    assert not r.activate_retry('worker', old)
    r.request('worker', 'new')
    assert not r.activate_retry('worker', old)
    assert r.pending()['worker']['checkpoint'] == 'new'


def test_legacy_refusal_withdrawn_and_resumed_with_receipt(tmp_path):
    r = cycle.Requests(tmp_path)
    r.request('worker', 'checkpoint')
    r.mark_refused('worker', 'dirty')
    assert r.withdraw_refused() == ['worker']
    assert r.withdraw_refused() == []
    old = r.retryable()['worker']
    assert r.activate_retry('worker', old)
    assert r.pending()['worker']['refused']['reason'] == 'dirty'


def test_background_grace_is_bounded_and_never_allows_replacement(tmp_path):
    r = cycle.Requests(tmp_path)
    r.request('worker', 'checkpoint')
    unknown = 'background shells cannot be read on the codex harness, so zero is not visible'
    assert cli._bounded_shell_refusal(unknown, tmp_path, 'worker')
    r.mark_refused('worker', unknown)
    assert cli._bounded_shell_refusal(unknown, tmp_path, 'worker')
    r.mark_refused('worker', unknown)
    assert not cli._bounded_shell_refusal(unknown, tmp_path, 'worker')
    r.request('worker', 'checkpoint', no_in_place=True)
    r.mark_refused('worker', unknown)
    r.mark_refused('worker', unknown)
    assert cli._bounded_shell_refusal(unknown, tmp_path, 'worker')


def test_same_refusal_is_redelivered_after_30m_and_failed_delivery_retries(tmp_path):
    from shantytown.notify import CycleBlockedNotifier
    r = cycle.Requests(tmp_path)
    r.request('worker', 'checkpoint')
    r.mark_refused('worker', 'dirty')
    r.withdraw_refused()
    messages, clock = [], [0]
    n = CycleBlockedNotifier(tmp_path, None, None, now=lambda: clock[0],
                             push=lambda *args: messages.append(args[-1]) or 'worker')
    assert n.sweep(r.retryable()) == ['worker']
    assert n.sweep(r.retryable()) == []
    clock[0] = 1800
    assert n.sweep(r.retryable()) == ['worker']
    assert 'withdrawn' in messages[0] and '--cancel' in messages[0]


def test_malformed_retry_is_unknown_and_not_overwritten(tmp_path):
    import pytest
    r = cycle.Requests(tmp_path)
    r.retry_path.parent.mkdir(parents=True)
    r.retry_path.write_text('not-json')
    with pytest.raises(ValueError):
        r.retryable()
    assert r.retry_path.read_text() == 'not-json'


def test_automatic_request_cannot_discard_a_suspended_checkpoint(tmp_path):
    r = cycle.Requests(tmp_path)
    r.request('worker', 'specific next step')
    r.mark_refused('worker', 'dirty')
    r.withdraw_refused()
    assert not r.request('worker', 'auto', auto=True, only_if_absent=True)
    assert r.require_replace('worker') is True
    assert r.retryable()['worker']['checkpoint'] == 'specific next step'
    assert 'worker' not in r.pending()
    assert r.settle_fresh_session('worker', r.retryable()['worker']['requested_at'] + 1)
    assert r.retryable() == {}
