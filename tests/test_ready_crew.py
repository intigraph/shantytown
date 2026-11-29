from types import SimpleNamespace
import json
import pytest
from shantytown import ready_crew as m


@pytest.fixture
def world(tmp_path, monkeypatch):
    from shantytown import stop_event
    monkeypatch.setattr(stop_event, '_stood_down', lambda root: False)
    monkeypatch.setattr(m.feed_check, 'haul_hold_reason', lambda root, name: '')
    monkeypatch.setattr(m.feed_check, 'admitted_haul', lambda rows, *a, **k: rows)
    cards = [SimpleNamespace(name='worker', pane='p-worker', role='worker', retired=False)]
    reg = SimpleNamespace(get=lambda name: next(a for a in cards if a.name == name))
    sent, pages, options = [], [], []
    screens = {'p-worker': 'idle'}
    panes = SimpleNamespace(exists=lambda p: p in screens,
                            capture=lambda p: screens[p],
                            dismiss_feedback=lambda p: options.append((p, 0)))
    rows = [dict(id='item', title='work', assignee='worker', priority=0, status='open')]
    clock = [0]
    w = m.ReadyCrewWaker(tmp_path, reg, panes, None, ready=lambda names: rows,
                         active=lambda names: [], idle=lambda: ['worker'], verdict=lambda card: None,
                         now=lambda: clock[0], push=lambda *a: sent.append(a[-1]) or 'worker',
                         page=lambda *a: pages.append(a[-1]) or 'admin')
    return SimpleNamespace(w=w, cards=cards, sent=sent, pages=pages, clock=clock,
                           screens=screens, options=options, rows=rows, root=tmp_path)


def test_still_idle_is_retried_next_tick_and_pages_after_three(world):
    x = world
    assert x.w.sweep(x.cards) == ['worker']
    x.clock[0] = 300
    assert x.w.sweep(x.cards) == ['worker']
    x.clock[0] = 600
    assert x.w.sweep(x.cards) == ['worker']
    assert len(x.sent) == 3 and len(x.pages) == 1
    assert 'item' in x.sent[0]


def test_progress_clears_episode_and_stale_census_is_unknown(world):
    x = world
    x.w.sweep(x.cards)
    x.clock[0] = 1000
    x.w.sweep(x.cards)
    assert 'over_15m 1' in m.metrics(x.root, now=1000)
    assert 'complete 0' in m.metrics(x.root, now=2000)
    x.w.idle = lambda: []
    x.w.sweep(x.cards)
    assert json.loads(x.w.path.read_text())['episodes'] == {}


def test_governor_holds_and_ephemeral_jobs_are_never_woken(world, monkeypatch):
    x = world
    monkeypatch.setattr(m.feed_check, 'admitted_haul', lambda *a, **k: [])
    assert x.w.sweep(x.cards) == []
    x.cards[0].name = 'eph-task-abcdef'
    x.w.idle = lambda: ['eph-task-abcdef']
    assert x.w.sweep(x.cards) == []
    assert x.sent == []


def test_only_exact_feedback_panel_is_dismissed_after_second_read(world):
    x = world
    x.screens['p-worker'] = '1 to review · 2 to send · 0 to dismiss'
    x.w.sweep(x.cards)
    assert x.options == [('p-worker', 0)]
    x.screens['p-worker'] = 'Permission required: 1 approve 2 deny'
    x.w.sweep(x.cards)
    assert len(x.options) == 1


def test_active_external_blocker_does_not_create_ready_work(world):
    x = world
    x.rows.clear()
    x.w.active = lambda names: [dict(id='held', assignee='worker', priority=0,
                                     open_blockers=['dep'], status='in_progress')]
    assert x.w.sweep(x.cards) == []
    assert x.sent == []


def test_refused_cycle_owner_receives_work_in_the_same_tick(world, monkeypatch):
    from shantytown import cli, cycle, feed_check
    x = world
    r = cycle.Requests(x.root)
    r.request('worker', 'resume safe work', 'item')
    req = r.pending()['worker']
    def refuse(args):
        r.mark_refused('worker', 'dirty workspace')
        return cli.REFUSED
    monkeypatch.setattr(cli, '_cmd_cycle', refuse)
    assert cli._serve_cycle_request(SimpleNamespace(root=x.root), 'worker', req) == cli.REFUSED
    assert not r.pending() and r.retryable()['worker']['checkpoint'] == 'resume safe work'
    assert x.w.sweep(x.cards) == ['worker']
    assert 'item' in x.sent[-1]


@pytest.mark.parametrize('panel,allowed', [
    ('1 to review · 2 to send · 0 to dismiss', True),
    ('Permission required: 1 allow, 2 deny', False),
    ('idle prompt', False),
    ('1 to review · 2 to send · 0 to dismiss\n❯ ', False),
    ('Example: 1 to review · 2 to send · 0 to dismiss', False),
])
def test_real_adapter_sends_zero_only_after_panel_read(monkeypatch, panel, allowed):
    from shantytown import tmux
    calls = []
    panes = tmux.Tmux()
    monkeypatch.setattr(panes, 'capture', lambda *a, **k: panel)
    monkeypatch.setattr(panes, '_refuse_in_mode', lambda p: None)
    monkeypatch.setattr(tmux, '_journal_send', lambda *a: None)
    monkeypatch.setattr(tmux.subprocess, 'run', lambda argv, **kw: calls.append(argv))
    assert panes.dismiss_feedback('p') is allowed
    assert bool(calls) is allowed
    if allowed:
        assert calls[0][-3:] == ['-l', '--', '0']
    assert '0' not in tmux.OPTION_KEYS


def test_plate_reranking_cannot_hide_a_continuing_idle_episode(world):
    x = world
    x.w.sweep(x.cards)
    x.clock[0] = 1000
    x.rows[0]['id'] = 'another-item'
    x.w.sweep(x.cards)
    assert 'over_15m 1' in m.metrics(x.root, now=1000)
    assert json.loads(x.w.path.read_text())['episodes']['worker']['attempts'] == 2


def test_early_delivery_alert_cannot_suppress_sustained_idle_alert(world):
    x = world
    for at in [0, 300, 600]:
        x.clock[0] = at
        x.w.sweep(x.cards)
    assert len(x.pages) == 1
    x.clock[0] = 45 * 60
    x.w.sweep(x.cards)
    assert len(x.pages) == 2  # >15-minute gauge held for another 30 minutes
    x.clock[0] += 300
    x.w.sweep(x.cards)
    assert len(x.pages) == 2
