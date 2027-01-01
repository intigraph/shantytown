"""Actual detector delay and notification delivery, with private-only seams."""
import json
from types import SimpleNamespace

import pytest

from shantytown import quiet_notice, quiet_time as quiet, quiet_detectors as detectors


def roster():
    cards = [SimpleNamespace(name=n, pane=n) for n in ['sattler', 'worker']]
    return SimpleNamespace(all=lambda: SimpleNamespace(exact=lambda: cards))


def test_signal_ends_lift_reaches_both_panes_by_180s(tmp_path, monkeypatch):
    (tmp_path / 'shantytown.toml').write_text('''
[[quiet_time.detector]]
name="media"
kind="process"
executable="private-fixture"
lift_delay=120
''')
    active = [True]
    monkeypatch.setitem(detectors.READERS, 'process', lambda *a: detectors.Signal(active[0]))
    reg, panes, sent = roster(), SimpleNamespace(exists=lambda p: True), []
    push = lambda r, p, n, text: sent.append((n, text)) or n
    run = lambda t: quiet_notice.sweep(tmp_path, quiet.probe(tmp_path, now=t),
                                      reg, panes, now=t, push=push, page=lambda *a: None)
    assert run(1000) == ['sattler', 'worker']
    active[0] = False
    assert run(1060) == []
    assert run(1120) == []
    assert run(1180) == ['sattler', 'worker']
    assert all('LIFTED' in text for _, text in sent[-2:])
    assert all('st fleet hold all --status' in text for _, text in sent[-2:])
    assert run(1240) == []


def test_failed_delivery_is_pending_then_retried_without_repeat(tmp_path):
    reg, panes = roster(), SimpleNamespace(exists=lambda p: True)
    held = quiet.Status((('media', quiet.Observation('active')),))
    receipt = []
    def push(r, p, name, text):
        receipt.append(name)
        return name if name == 'sattler' or receipt.count(name) > 1 else None
    run = lambda: quiet_notice.sweep(tmp_path, held, reg, panes, now=1000, push=push)
    assert run() == ['sattler']
    assert json.loads((tmp_path/'notify/quiet_time_delivery.json').read_text())['pending'] == ['worker']
    assert run() == ['worker']
    assert run() == []
    assert receipt == ['sattler', 'worker', 'worker']


def test_prolonged_hold_and_failed_slowdown_page_without_clearing(tmp_path):
    reg, panes, pages = roster(), SimpleNamespace(exists=lambda p: True), []
    held = quiet.Status((('media', quiet.Observation('active')),))
    page = lambda r, p, text: pages.append(text) or 'sattler'
    run = lambda t, **kw: quiet_notice.sweep(tmp_path, held, reg, panes, now=t,
        push=lambda *a: 'ok', page=page, **kw)
    run(1000)
    run(2799)
    assert pages == []
    run(2800)
    run(2860)
    assert len(pages) == 1 and '30 minutes' in pages[0]
    run(2920, slowdown_unknown=True)
    run(2980, slowdown_unknown=True)
    assert len(pages) == 2 and 'provenance' in pages[1]
    assert held.held


def test_initial_clear_silent_unknown_page_retries_and_corruption_refuses(tmp_path):
    reg, panes, pages = roster(), SimpleNamespace(exists=lambda p: True), []
    clear = quiet.Status((('media', quiet.Observation('clear')),))
    kwargs = dict(push=lambda *a: 'ok', page=lambda *a: pages.append(a[-1]) or None)
    assert quiet_notice.sweep(tmp_path, clear, reg, panes, **kwargs) == []
    unknown = quiet.Status((('media', quiet.Observation('unknown')),))
    quiet_notice.sweep(tmp_path, unknown, reg, panes, **kwargs)
    quiet_notice.sweep(tmp_path, unknown, reg, panes, **kwargs)
    assert len(pages) == 2
    (tmp_path/'notify/quiet_time_delivery.json').write_text('broken')
    with pytest.raises(ValueError):
        quiet_notice.sweep(tmp_path, clear, reg, panes, **kwargs)


def test_clear_peer_does_not_hide_unknown_and_journal_failure_sends_nothing(tmp_path, monkeypatch):
    reg, panes, pages = roster(), SimpleNamespace(exists=lambda p: True), []
    mixed = quiet.Status((('media', quiet.Observation('clear')),
                          ('gaming', quiet.Observation('unknown'))))
    assert mixed.state == 'clear'
    quiet_notice.sweep(tmp_path, mixed, reg, panes, push=lambda *a: 'ok',
                       page=lambda *a: pages.append(a[-1]) or 'sattler')
    assert len(pages) == 1
    sent = []
    monkeypatch.setattr(quiet_notice, 'write_json_atomic',
                        lambda *a: (_ for _ in ()).throw(OSError('fixture journal unavailable')))
    with pytest.raises(OSError):
        quiet_notice.sweep(tmp_path, quiet.Status((('media', quiet.Observation('active')),)),
                           reg, panes, push=lambda *a: sent.append(a) or 'ok')
    assert sent == []


def test_upgrade_from_legacy_hold_announces_lift_without_old_ledger_mutation(tmp_path):
    folder = tmp_path/'notify'
    folder.mkdir()
    legacy = folder/'gaming_hold.json'
    raw = '{"local":{"key":"held:media","risk":0,"failure":false}}'
    legacy.write_text(raw)
    clear = quiet.Status((('media', quiet.Observation('clear')),))
    seen = []
    assert quiet_notice.sweep(tmp_path, clear, roster(), SimpleNamespace(exists=lambda p: True),
        push=lambda r, p, name, text: seen.append(text) or name) == ['sattler', 'worker']
    assert all('LIFTED' in text for text in seen)
    assert legacy.read_text() == raw


def test_upgrade_still_held_starts_prolonged_hold_clock(tmp_path):
    (tmp_path/'notify').mkdir()
    (tmp_path/'notify/gaming_hold.json').write_text('{"local":{"key":"held:media"}}')
    held = quiet.Status((('media', quiet.Observation('active')),))
    pages = []
    run = lambda t: quiet_notice.sweep(tmp_path, held, roster(),
        SimpleNamespace(exists=lambda p: True), now=t, push=lambda *a: 'ok',
        page=lambda *a: pages.append(a[-1]) or 'sattler')
    assert run(1000) == ['sattler', 'worker']
    run(2800)
    assert len(pages) == 1


def test_pending_delivery_metric_retains_failures_and_corruption(tmp_path):
    assert 'notice_pending 0\n' in quiet_notice.metrics(tmp_path)
    held = quiet.Status((('media', quiet.Observation('active')),))
    quiet_notice.sweep(tmp_path, held, roster(), SimpleNamespace(exists=lambda p: True),
                       push=lambda *a: None)
    assert 'notice_pending 2\n' in quiet_notice.metrics(tmp_path)
    quiet_notice.sweep(tmp_path, held, roster(), SimpleNamespace(exists=lambda p: True),
                       push=lambda *a: 'ok')
    assert 'notice_pending 0\n' in quiet_notice.metrics(tmp_path)
    (tmp_path/'notify/quiet_time_delivery.json').write_text('broken')
    assert 'notice_pending 1\n' in quiet_notice.metrics(tmp_path)


@pytest.mark.parametrize("legacy_held", [True, False])
def test_actual_cli_first_clear_migrates_before_legacy_write(tmp_path, monkeypatch, legacy_held):
    from shantytown import cli, config, notify
    folder = tmp_path / 'notify'
    folder.mkdir()
    legacy = folder / 'gaming_hold.json'
    if legacy_held:
        legacy.write_text('{"local":{"key":"held:media","risk":0,"failure":false}}')
    clear = quiet.Status((('media', quiet.Observation('clear')),))
    reg, panes, sent = roster(), SimpleNamespace(exists=lambda p: True), []
    monkeypatch.setattr(config, 'load', lambda root: SimpleNamespace(quiet_time=SimpleNamespace(detectors=[])))
    monkeypatch.setattr(cli.quiet_time_mod, 'probe', lambda root: clear)
    monkeypatch.setattr(cli, '_registry', lambda a: reg)
    monkeypatch.setattr(cli, '_panes', lambda a: panes)
    monkeypatch.setattr(notify, 'push_to_own_pane', lambda r, p, n, text, **kw: sent.append((n, text)) or n)
    monkeypatch.setattr(notify, 'push_to_admin', lambda *a: pytest.fail('unexpected admin delivery'))
    args = SimpleNamespace(root=tmp_path, kind='all', metrics=None, slowdown=False,
                           probe=True, status=False, enable_detection=False,
                           disable_detection=False, clear=False)
    assert cli._cmd_hold(args) == 0
    assert len(sent) == (2 if legacy_held else 0)
    assert all('LIFTED' in text for _, text in sent)
    if legacy_held:
        assert json.loads(legacy.read_text())['local']['key'] == 'clear:'
    sent.clear()
    assert cli._cmd_hold(args) == 0
    assert sent == []


def test_actual_cli_journal_failure_retains_legacy_for_retry(tmp_path, monkeypatch):
    from shantytown import cli, config, notify
    (tmp_path / 'notify').mkdir()
    legacy = tmp_path / 'notify/gaming_hold.json'
    raw = '{"local":{"key":"held:media","risk":0,"failure":false}}'
    legacy.write_text(raw)
    clear = quiet.Status((('media', quiet.Observation('clear')),))
    reg, panes = roster(), SimpleNamespace(exists=lambda p: True)
    monkeypatch.setattr(config, 'load', lambda root: SimpleNamespace(quiet_time=SimpleNamespace(detectors=[])))
    monkeypatch.setattr(cli.quiet_time_mod, 'probe', lambda root: clear)
    monkeypatch.setattr(cli, '_registry', lambda a: reg)
    monkeypatch.setattr(cli, '_panes', lambda a: panes)
    monkeypatch.setattr(quiet_notice, 'write_json_atomic', lambda *a: (_ for _ in ()).throw(OSError('private journal failure')))
    monkeypatch.setattr(notify, 'push_to_own_pane', lambda *a: pytest.fail('unexpected pane delivery'))
    monkeypatch.setattr(cli, '_gaming_advisory', lambda *a: pytest.fail('legacy state must survive'))
    args = SimpleNamespace(root=tmp_path, kind='all', metrics=None, slowdown=False,
                           probe=True, status=False, enable_detection=False,
                           disable_detection=False, clear=False)
    assert cli._cmd_hold(args) == 0
    assert legacy.read_text() == raw


def test_a_lift_supersedes_the_stranded_hold_notice_custody(tmp_path):
    # aegis-185l: the hold body typed earlier must never be resent after a lift.
    from shantytown import delivery
    from shantytown.attribution import ST_TEND, attribute
    reg, panes = roster(), SimpleNamespace(exists=lambda p: True)
    held = quiet.Status((('media', quiet.Observation('active')),))
    sent = []
    push = lambda r, p, name, text: sent.append(text) or name
    quiet_notice.sweep(tmp_path, held, reg, panes, now=1000, push=push, page=lambda *a: None)
    hold = attribute(sent[-1], ST_TEND)
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(hold, 17.0)
        custody.finish('queued')
        custody.record = None
        custody.begin('[from sattler] real mail', 17.0)
        custody.finish('queued')
    lifted = quiet.Status((('media', quiet.Observation('clear')),))
    quiet_notice.sweep(tmp_path, lifted, reg, panes, now=1060, push=push, page=lambda *a: None)
    assert 'LIFTED' in sent[-1]
    states = {json.loads(p.read_text())['text']: json.loads(p.read_text())['state']
              for p in (tmp_path / 'delivery').glob('send-*.json')}
    assert states == {hold: 'superseded', '[from sattler] real mail': 'queued'}
    assert quiet_notice.is_notice(hold) and not quiet_notice.is_notice('[from sattler] real mail')


def test_mail_quoting_the_marker_is_not_superseded_but_a_genuine_notice_is(tmp_path):
    # Review of #386: recognition is bound to tend's own notice, not a substring.
    from shantytown import delivery
    from shantytown.attribution import ST_TEND, attribute
    reg, panes = roster(), SimpleNamespace(exists=lambda p: True)
    held = quiet.Status((('media', quiet.Observation('active')),))
    sent = []
    push = lambda r, p, name, text: sent.append(text) or name
    quiet_notice.sweep(tmp_path, held, reg, panes, now=1000, push=push, page=lambda *a: None)
    hold = attribute(sent[-1], ST_TEND)
    quoted = '[from sattler] tend said:' + quiet_notice.NOTICE_MARK + ' please read the item'
    for text in (hold, quoted):
        with delivery.Custody(tmp_path, 'worker') as custody:
            custody.begin(text, 17.0)
            custody.finish('queued')
    lifted = quiet.Status((('media', quiet.Observation('clear')),))
    quiet_notice.sweep(tmp_path, lifted, reg, panes, now=1060, push=push, page=lambda *a: None)
    states = {json.loads(p.read_text())['text']: json.loads(p.read_text())['state']
              for p in (tmp_path / 'delivery').glob('send-*.json')}
    assert states == {hold: 'superseded', quoted: 'queued'}
    assert not quiet_notice.is_notice(quoted)
    assert not quiet_notice.is_notice(attribute('a tend note' + quiet_notice.NOTICE_MARK, ST_TEND))


def _crew():
    cards = {n: SimpleNamespace(name=n, pane='%' + n) for n in ['sattler', 'worker']}
    def get(name):
        return cards[name]
    return SimpleNamespace(get=get, all=lambda: SimpleNamespace(exact=lambda: list(cards.values())))


def test_busy_codex_deferral_is_recorded_retried_and_cleared_on_idle(tmp_path):
    from shantytown.tmux import PaneSubmissionUnverified
    busy, typed, logged = {'%worker'}, [], []
    def send(pane, text):
        if pane in busy:
            raise PaneSubmissionUnverified(f'UNVERIFIED: busy Codex delivery to {pane} deferred; nothing typed')
        typed.append(pane)
    panes = SimpleNamespace(exists=lambda p: True, send=send)
    held = quiet.Status((('media', quiet.Observation('active')),))
    ledger = tmp_path / 'notify/quiet_time_delivery.json'
    run = lambda t: quiet_notice.sweep(tmp_path, held, _crew(), panes, now=t,
                                       page=lambda *a: None, log=logged.append)
    assert run(1000) == ['sattler']
    data = json.loads(ledger.read_text())
    assert data['pending'] == ['worker']
    assert data['deferred'] == {'worker': {'first_deferred': 1000, 'reason': 'busy-codex'}}
    assert logged == ['quiet-time transition deferred: worker (busy-codex)']
    metric = quiet_notice.metrics(tmp_path, now=1000)
    assert 'shantytown_quiet_time_notice_pending 1\n' in metric
    assert 'shantytown_quiet_time_notice_pending_by_reason{reason="busy-codex"} 1\n' in metric
    # Retried while still busy: the first deferral keeps its time and the gauge ages.
    assert run(1090) == []
    assert json.loads(ledger.read_text())['deferred']['worker']['first_deferred'] == 1000
    assert len(logged) == 2
    assert 'shantytown_quiet_time_notice_pending_oldest_seconds 90\n' in quiet_notice.metrics(tmp_path, now=1090)
    busy.clear()
    assert run(1120) == ['worker']
    data = json.loads(ledger.read_text())
    assert data['pending'] == [] and data['deferred'] == {}
    assert typed == ['%sattler', '%worker']
    metric = quiet_notice.metrics(tmp_path, now=1200)
    assert 'shantytown_quiet_time_notice_pending 0\n' in metric
    assert 'shantytown_quiet_time_notice_pending_oldest_seconds 0\n' in metric
    assert 'pending_by_reason{' not in metric


@pytest.mark.parametrize('case, reason', [
    ('not-agent', 'pane-not-agent'), ('gone', 'pane-gone'), ('no-card', 'no-card')])
def test_every_deferral_names_its_reason(tmp_path, case, reason):
    from shantytown.tmux import PaneNotAgent
    crew = _crew()
    if case == 'no-card':
        real = crew.get
        crew.get = lambda name: (_ for _ in ()).throw(LookupError(name)) if name == 'worker' else real(name)
    def send(pane, text):
        if pane == '%worker':
            raise PaneNotAgent('pane %worker is a shell')
    exists = lambda p: not (case == 'gone' and p == '%worker')
    # The roster lists the pane as live when the notice is journaled; it goes
    # before the push, which is the race this reason names.
    panes = SimpleNamespace(exists=lambda p: True, send=send)
    held = quiet.Status((('media', quiet.Observation('active')),))
    quiet_notice.sweep(tmp_path, held, crew, panes, now=1000, page=lambda *a: None,
                       log=lambda line: None)
    panes.exists = exists
    logged = []
    quiet_notice.sweep(tmp_path, held, crew, panes, now=1030, page=lambda *a: None,
                       log=logged.append)
    data = json.loads((tmp_path / 'notify/quiet_time_delivery.json').read_text())
    assert data['deferred']['worker']['reason'] == reason
    assert data['deferred']['worker']['first_deferred'] == 1000
    assert logged == [f'quiet-time transition deferred: worker ({reason})']
    assert f'pending_by_reason{{reason="{reason}"}} 1\n' in quiet_notice.metrics(tmp_path, now=1030)


def test_unreadable_ledger_is_still_pending_and_ages(tmp_path):
    import os
    ledger = tmp_path / 'notify/quiet_time_delivery.json'
    ledger.parent.mkdir()
    ledger.write_text('broken')
    os.utime(ledger, (500, 500))
    metric = quiet_notice.metrics(tmp_path, now=800)
    assert 'shantytown_quiet_time_notice_pending 1\n' in metric
    assert 'shantytown_quiet_time_notice_pending_oldest_seconds 300\n' in metric
    assert 'pending_by_reason{reason="unreadable"} 1\n' in metric


def _job_ledger(root, name, state):
    folder = root / 'ephemeral'
    folder.mkdir(exist_ok=True)
    (folder / f'{name}.json').write_text(json.dumps({'name': name, 'state': state}))


def _eph_run(tmp_path, *, ledger_state, pane_live=False, card_names=('sattler',)):
    """A transition journaled while job and crew had cards; the job's card goes
    before delivery, as teardown removes it."""
    from shantytown.tmux import PaneNotAgent
    job = 'eph-task-spino-71'
    names = ['sattler', 'worker', job]
    cards = {n: SimpleNamespace(name=n, pane='%' + n) for n in names}
    crew = SimpleNamespace(all=lambda: SimpleNamespace(exact=lambda: list(cards.values())),
                           get=lambda n: cards[n])
    typed, logged = [], []
    def send(pane, text):
        if pane in ('%worker', '%' + job):
            raise PaneNotAgent(f'pane {pane} is a shell')
        typed.append(pane)
    panes = SimpleNamespace(exists=lambda p: p != f'st-{job}' or pane_live, send=send)
    held = quiet.Status((('media', quiet.Observation('active')),))
    _job_ledger(tmp_path, job, 'live')
    quiet_notice.sweep(tmp_path, held, crew, panes, now=1000, page=lambda *a: None,
                       log=lambda line: None)
    assert job in json.loads((tmp_path / 'notify/quiet_time_delivery.json').read_text())['pending']
    for name in list(cards):
        if name not in card_names and name != 'worker':
            del cards[name]
    if ledger_state is None:
        (tmp_path / 'ephemeral' / f'{job}.json').unlink()
    else:
        _job_ledger(tmp_path, job, ledger_state)
    quiet_notice.sweep(tmp_path, held, crew, panes, now=1030, page=lambda *a: None,
                       log=logged.append)
    data = json.loads((tmp_path / 'notify/quiet_time_delivery.json').read_text())
    return job, data, typed, logged


@pytest.mark.parametrize('ledger_state', ['done', None])
def test_an_ended_job_is_dropped_with_a_receipt_and_crew_stays_pending(tmp_path, ledger_state):
    # Three notices to ended jobs stayed no-card on every tick and held the
    # pending alert up; a job that has ended will never read one.
    job, data, typed, logged = _eph_run(tmp_path, ledger_state=ledger_state)
    assert job not in data['pending']
    assert data['receipts'][job] == {'reason': 'recipient-ended', 'at': 1030}
    assert f'quiet-time transition dropped: {job} (recipient-ended)' in logged
    # The crew deferral is untouched: only the gone job is settled.
    assert data['pending'] == ['worker']
    metric = quiet_notice.metrics(tmp_path, now=1030)
    assert 'shantytown_quiet_time_notice_pending 1\n' in metric
    assert 'reason="no-card"' not in metric


def test_a_live_cardless_job_gets_its_pane_notice(tmp_path):
    job, data, typed, logged = _eph_run(tmp_path, ledger_state='live', pane_live=True)
    assert job not in data['pending']
    assert data['receipts'][job]['reason'] == 'delivered-pane'
    assert typed[-1] == f'st-{job}'


def test_a_live_cardless_job_without_a_pane_is_skipped_with_a_receipt(tmp_path):
    job, data, typed, logged = _eph_run(tmp_path, ledger_state='live', pane_live=False)
    assert job not in data['pending']
    assert data['receipts'][job]['reason'] == 'skipped-no-card'
    assert f'st-{job}' not in typed
    assert 'reason="no-card"' not in quiet_notice.metrics(tmp_path, now=1030)


def test_a_crew_member_without_a_card_still_stays_pending(tmp_path):
    # The settlement is for ephemeral jobs only; it must not silently swallow
    # crew deliveries, so this is the case that keeps it able to say no.
    crew = _crew()
    real = crew.get
    crew.get = lambda name: (_ for _ in ()).throw(LookupError(name)) if name == 'worker' else real(name)
    panes = SimpleNamespace(exists=lambda p: True, send=lambda pane, text: None)
    held = quiet.Status((('media', quiet.Observation('active')),))
    quiet_notice.sweep(tmp_path, held, crew, panes, now=1000, page=lambda *a: None,
                       log=lambda line: None)
    data = json.loads((tmp_path / 'notify/quiet_time_delivery.json').read_text())
    assert data['pending'] == ['worker']
    assert data.get('receipts') == {}
    assert 'pending_by_reason{reason="no-card"} 1\n' in quiet_notice.metrics(tmp_path, now=1000)


def test_single_timeout_changes_build_gate_without_crew_notices(tmp_path, monkeypatch):
    from shantytown import cli

    (tmp_path / 'shantytown.toml').write_text('''
[[quiet_time.detector]]
name="media"
kind="process"
effect="no-heavy-builds"
executable="private-fixture"
''')
    monkeypatch.setattr(cli, '_warn_if_no_store', lambda a: None)
    sent = []
    for active in (False, None, False):
        monkeypatch.setitem(detectors.READERS, 'process', lambda *a: detectors.Signal(active))
        status = quiet.probe(tmp_path)
        quiet_notice.sweep(tmp_path, status, roster(), SimpleNamespace(exists=lambda p: True),
                           push=lambda *a: sent.append(a) or True, page=lambda *a: True)
        if active is None:
            assert json.loads((tmp_path/'quiet_time/media/state.json').read_text())['state'] == 'unknown'
            assert 'probe_ok{reason="media"} 0' in quiet.metrics(status)
            for flag in ('--status', '--builds-status'):
                assert cli.main(['--root', str(tmp_path), 'hold', 'all', flag]) == cli.CANNOT_TELL
    assert sent == []


def test_crew_unknown_requires_three_consecutive_probes_then_one_recovery(tmp_path):
    pages = []
    def run(state):
        status = quiet.Status((('media', quiet.Observation(state)),))
        return quiet_notice.sweep(tmp_path, status, roster(), SimpleNamespace(exists=lambda p: True),
                                  push=lambda *a: True, page=lambda *a: pages.append(a) or True)

    both = ['sattler', 'worker']
    for state in ('unknown', 'unknown', 'clear', 'unknown', 'unknown'):
        assert run(state) == []
    assert run('unknown') == both
    assert run('unknown') == []
    assert len(pages) == 2
    assert run('clear') == both
    assert run('clear') == []
    assert run('unknown') == []
    assert run('active') == both


@pytest.mark.parametrize('fail_first', [False, True])
def test_slow_hold_push_resumes_without_starving_other_panes(tmp_path, monkeypatch, fail_first):
    clock = 0
    attempts = []
    monkeypatch.setattr(quiet_notice, 'time', SimpleNamespace(monotonic=lambda: clock))
    def push(reg, panes, name, message):
        nonlocal clock
        attempts.append(name)
        clock += 30
        return not fail_first or len(attempts) > 1

    held = quiet.Status((('media', quiet.Observation('active')),))
    def run():
        return quiet_notice.sweep(tmp_path, held, roster(), SimpleNamespace(exists=lambda p: True),
                                  now=1000, push=push)

    assert run() == ([] if fail_first else ['sattler'])
    assert attempts == ['sattler']
    assert run() == ['worker']
    assert run() == (['sattler'] if fail_first else [])
    assert run() == []
    assert attempts == ['sattler', 'worker'] + (['sattler'] if fail_first else [])


def test_uncertain_build_notice_waits_for_exact_proof_across_sweeps(tmp_path):
    import hashlib
    from shantytown.protocols import SubmissionObserved
    from shantytown.tmux import PaneSubmissionUnverified

    typed, probes = [], []
    proof = None

    def send(pane, text):
        typed.append((pane, text))
        if pane == '%worker':
            raise PaneSubmissionUnverified('submission not observed')

    def observe(*args):
        probes.append(args)
        return proof

    def run(t, state='active'):
        status = quiet.Status((('media', quiet.Observation(state)),),
                              (('media', 'no-heavy-builds'),))
        panes = SimpleNamespace(exists=lambda p: True, send=send,
                                session_created=lambda p: 42, runtime_identity=lambda p: 'runtime',
                                observed_submission=observe)
        return quiet_notice.sweep(tmp_path, status, _crew(), panes, now=t)

    assert run(1000) == ['sattler']
    pane, body = typed[-1]
    assert 'HEAVY BUILDS HELD' in body
    assert run(1060) == []
    assert len(typed) == 2
    assert probes == [(pane, body, 42, 1000, 'runtime', 'worker')]
    proof = SubmissionObserved(pane, 'wrong')
    assert run(1120) == []
    metric = quiet_notice.metrics(tmp_path, now=1120)
    assert 'pending_by_reason{reason="submission-unverified"} 1' in metric
    assert 'pending_oldest_seconds 120' in metric
    proof = SubmissionObserved(pane, hashlib.sha256(body.encode()).hexdigest())
    assert run(1180) == ['worker']
    assert run(1240) == []
    assert len(typed) == 2
    assert 'notice_pending 0\n' in quiet_notice.metrics(tmp_path)
    assert run(1300, 'clear') == ['sattler']
    assert 'LIFTED' in typed[-1][1]
    assert run(1360) == ['sattler']
    assert typed[-1] == (pane, body)
    assert len(typed) == 6


def test_legacy_uncertain_recipient_is_not_retyped_or_assumed_delivered(tmp_path):
    path = tmp_path / 'notify/quiet_time_delivery.json'
    path.parent.mkdir()
    path.write_text(json.dumps(dict(key='held:media', since=1000, message='hold',
        pending=['worker', 'peer'], deferred={'worker': dict(
            first_deferred=1010, reason='submission-unverified')})))
    held = quiet.Status((('media', quiet.Observation('active')),))
    attempts = []
    for t in (1100, 1200):
        quiet_notice.sweep(tmp_path, held, roster(), None, now=t,
                           push=lambda r, p, n, text: attempts.append(n) or n)
    assert attempts == ['peer']
    assert json.loads(path.read_text())['pending'] == ['worker']
    assert 'pending_oldest_seconds 190' in quiet_notice.metrics(tmp_path, now=1200)


@pytest.mark.parametrize('refusal', ['nothing typed', 'nothing added'])
def test_explicit_no_input_refusal_retries(tmp_path, refusal):
    from shantytown.tmux import PaneSubmissionUnverified

    typed = []

    def send(pane, text):
        if pane == '%worker' and len(typed) == 1:
            raise PaneSubmissionUnverified(f'UNVERIFIED: {refusal}')
        typed.append(pane)

    held = quiet.Status((('media', quiet.Observation('active')),))
    panes = SimpleNamespace(exists=lambda p: True, send=send)
    assert quiet_notice.sweep(tmp_path, held, _crew(), panes) == ['sattler']
    panes.send = lambda pane, text: typed.append(pane)
    assert quiet_notice.sweep(tmp_path, held, _crew(), panes) == ['worker']
    assert typed == ['%sattler', '%worker']


def test_interrupted_send_does_not_replay_or_block_peer(tmp_path):
    typed = []

    def send(pane, text):
        typed.append(pane)
        if len(typed) == 1:
            raise InterruptedError

    held = quiet.Status((('media', quiet.Observation('active')),))
    panes = SimpleNamespace(exists=lambda p: True, send=send)
    with pytest.raises(InterruptedError):
        quiet_notice.sweep(tmp_path, held, _crew(), panes)
    assert quiet_notice.sweep(tmp_path, held, _crew(), panes) == ['worker']
    assert typed == ['%sattler', '%worker']
    assert 'pending_by_reason{reason="submission-unverified"} 1' in quiet_notice.metrics(tmp_path)
