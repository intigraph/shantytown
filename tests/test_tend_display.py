"""Display fixtures must not touch the operator's deployment or HOME."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from types import SimpleNamespace
import os
import time

import pytest

from shantytown import cli, crew_display_cache as cache, tend_display as display

LINUX_ONLY = pytest.mark.linux_only('/proc boot_id for the display cache')


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(display, 'key', lambda a: a.scope)
    return SimpleNamespace(scope='a' * 64, dry_run=False, root=tmp_path)


def payload():
    return dict(rows=[dict(host='local', name='one', role='worker', state='up',
                           settings='current', work='busy', pane='pane')],
                busy=1, total=1, coverage=dict(scope='fleet', complete=True))


@LINUX_ONLY
def test_one_shared_producer_across_agents_and_sessions(scoped, monkeypatch):
    calls = []
    monkeypatch.setattr(display, 'bounded_observation', lambda *args: calls.append(args) or payload())
    for agent in ('one', 'two'):
        monkeypatch.setenv('SHANTY_AGENT', agent)
        monkeypatch.setenv('QUIPU_SESSION', agent)
        display.publish(scoped, [agent], 'panes', 'runtime')
    assert len(calls) == 1
    assert display.read(scoped)[0]['busy'] == 1


def test_scope_isolation_and_missing_never_falls_back_live(scoped, monkeypatch, capsys):
    monkeypatch.setattr(display, 'bounded_observation', lambda *args: payload())
    display.publish(scoped, [], None, None)
    scoped.scope = 'b' * 64
    monkeypatch.setenv('QUIPU_AGENT', 'shanty-status')
    assert display.status_command(scoped) == 2
    assert 'UNKNOWN' in capsys.readouterr().out
    monkeypatch.setattr(cli, '_registry', lambda *_: pytest.fail('live registry fallback'))
    assert cli._cmd_crew(scoped) == 2


@LINUX_ONLY
def test_failed_refresh_retains_original_age_then_unknown(scoped, monkeypatch, capsys):
    clock = [1000.0]
    monkeypatch.setattr(display.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(display, 'bounded_observation', lambda *args: payload())
    display.publish(scoped, [], None, None)
    original = display.read(scoped)[0]
    clock[0] += 301
    def failed(*args):
        raise ValueError('partial')
    monkeypatch.setattr(display, 'bounded_observation', failed)
    display.publish(scoped, [], None, None)
    monkeypatch.setenv('QUIPU_AGENT', 'shanty-status')
    scoped.count = True
    assert display.status_command(scoped) == 0
    assert 'STALE DISPLAY age=301s' in capsys.readouterr().out
    assert display.read(scoped)[0]['sampled_at'] == original['sampled_at']
    clock[0] = 2800
    assert display.status_command(scoped) == 2
    assert 'UNKNOWN' in capsys.readouterr().out


@LINUX_ONLY
def test_concurrent_publication_atomic_and_single_flight(scoped, monkeypatch):
    calls = []
    def build(*args):
        calls.append(1)
        time.sleep(.02)
        return payload()
    monkeypatch.setattr(display, 'bounded_observation', build)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: display.publish(scoped, [], None, None), range(8)))
    assert len(calls) == 1
    assert display.read(scoped)[0]['rows'] == payload()['rows']


def test_canonical_rows_count_and_census_reuse(scoped, monkeypatch):
    from shantytown import triage
    seen = []
    rows = [dict(work=triage.BUSY), dict(work=triage.IDLE), dict(work='waiting')]
    def canonical(args):
        import json
        seen.append(args)
        print(json.dumps(dict(complete=True, errors=[], agents=rows, scope='fleet', host='local')))
        return 0
    monkeypatch.setattr(cli, '_cmd_crew', canonical)
    value = display.observation(scoped, ['already-resolved'], 'panes', 'runtime')
    assert seen[0]._tend_display_inputs == (['already-resolved'], 'panes', 'runtime')
    assert seen[0].no_priority_advice is True
    assert value['busy'] == 1 and value['total'] == 2
    assert value['rows'] == rows
    rows[0]['work'] = '?'
    with pytest.raises(ValueError, match='unknown'):
        display.observation(scoped, [], None, None)


def test_partial_canonical_is_not_zero(scoped, monkeypatch):
    def partial(args):
        print('{"complete":false,"agents":[],"errors":["peer UNKNOWN"]}')
        return 2
    monkeypatch.setattr(cli, '_cmd_crew', partial)
    with pytest.raises(ValueError):
        display.observation(scoped, [], None, None)


def test_interactive_and_admission_options_stay_live(scoped, monkeypatch):
    monkeypatch.setattr(display, 'read', lambda *_: pytest.fail('decision used display'))
    assert display.status_command(scoped) is None
    monkeypatch.setenv('QUIPU_AGENT', 'shanty-status')
    for flag in ('json', 'governor', 'pane_state', 'local', 'display_snapshot'):
        args = SimpleNamespace(**vars(scoped), **{flag: True})
        assert display.status_command(args) is None


def _assert_no_child_left():
    with pytest.raises(ChildProcessError):
        os.waitpid(-1, os.WNOHANG)


def test_child_deadline_is_bounded_and_reaped(scoped, monkeypatch):
    monkeypatch.setattr(display, 'DEADLINE', .05)
    monkeypatch.setattr(display, 'observation', lambda *args: time.sleep(5))
    started = time.monotonic()
    with pytest.raises(ValueError, match='deadline'):
        display.bounded_observation(scoped, [], None, None)
    assert time.monotonic() - started < 1
    _assert_no_child_left()


def test_an_unreaped_deadline_child_is_detected(scoped, monkeypatch):
    # The check above must say no when the deadline path forgets its own child.
    forgotten = []
    monkeypatch.setattr(display, 'DEADLINE', .05)
    monkeypatch.setattr(display, 'observation', lambda *args: time.sleep(5))
    with monkeypatch.context() as broken:
        broken.setattr(os, 'waitpid', lambda pid, flags: forgotten.append(pid) or (pid, 0))
        with pytest.raises(ValueError, match='deadline'):
            display.bounded_observation(scoped, [], None, None)
    assert len(forgotten) == 1
    try:
        with pytest.raises(pytest.fail.Exception, match='DID NOT RAISE'):
            _assert_no_child_left()
    finally:
        with suppress(ChildProcessError):       # the check itself may have reaped it
            os.waitpid(forgotten[0], 0)
    _assert_no_child_left()


def test_real_scope_separates_root_graph_namespace_audience_not_session(tmp_path, monkeypatch):
    args = SimpleNamespace(root=tmp_path, backend='files', registry='files', repo=None)
    first = display.key(args)
    monkeypatch.setenv('SHANTY_AGENT', 'another')
    monkeypatch.setenv('QUIPU_SESSION', 'another-session')
    assert display.key(args) == first
    for name in ('SEEDS_GRAPH', 'SHANTY_ONTO_NS', 'SEEDS_AUDIENCE'):
        with monkeypatch.context() as scoped_env:
            scoped_env.setenv(name, 'different-scope')
            assert display.key(args) != first
    args.root = tmp_path / 'other'
    args.root.mkdir()
    assert display.key(args) != first


def test_successful_child_returns_complete_payload(scoped, monkeypatch):
    monkeypatch.setattr(display, 'observation', lambda *args: payload())
    assert display.bounded_observation(scoped, [], None, None) == payload()


def test_real_canonical_cli_reuses_census_and_matches_count(tmp_path, monkeypatch):
    import json
    from shantytown.tmux import NullPanes
    root = tmp_path / 'world'
    (root / 'crew').mkdir(parents=True)
    for name in ('one', 'two'):
        (root / 'crew' / (name + '.json')).write_text(json.dumps(
            dict(role='worker', pane='p-' + name)))
    args = SimpleNamespace(root=root, backend='files', registry='files', repo=None)
    agents = cli._registry(args).all().exact()
    panes = NullPanes(screen='✻ Envisioning… (12s · esc to interrupt)\n? for shortcuts',
                      live={'p-one', 'p-two'})
    runtime = cli._runtime(args, panes)
    monkeypatch.setattr(cli, '_registry', lambda *_: pytest.fail('duplicate registry census'))
    monkeypatch.setattr(cli, '_panes', lambda *_: pytest.fail('duplicate pane resolution'))
    monkeypatch.setattr(cli, '_runtime', lambda *_: pytest.fail('duplicate runtime resolution'))
    value = display.observation(args, agents, panes, runtime)
    assert value['busy'] == 2 and value['total'] == 2
    assert {row['name'] for row in value['rows']} == {'one', 'two'}
    assert all(row['work'] == 'busy' for row in value['rows'])
