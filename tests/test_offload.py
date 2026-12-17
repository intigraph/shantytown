"""A shared workstation accepts one job and yields the whole pane to foreground use."""
import json
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, config, ephemeral as eph
from test_launch_refusal_reason import launch  # noqa: F401
from test_ephemeral import store, _st  # noqa: F401


def register(root):
    signal = root / 'foreground.json'
    with (root / 'shantytown.toml').open('a') as f:
        f.write(f'foreground_signal = "{signal}"\n[host]\nname = "spare"\n')
    return signal


def publish(signal, *, signed_in=True, gaming=False, heavy_video=False):
    signal.write_text(json.dumps(dict(signed_in=signed_in, gaming=gaming,
                                      heavy_video=heavy_video)))


def test_offload_registration_and_reservation(store):
    root, _, launches = store
    signal = register(root)
    policy = config.load(root).ephemeral
    assert eph.pooled(policy, {"size": 4}).max_agents == 1
    assert _st(root, '--pool', 'size', '4') == cli.REFUSED
    args = ('--ephemeral', '--job', 'task', '--repo', 'o/n', '--item')
    publish(signal)
    assert _st(root, *args, 'it-1') == cli.OK
    assert _st(root, *args, 'it-2') == cli.OK
    assert len(launches) == 1 and len(eph.tickets(root)) == 1
    [job] = eph.live(root)
    assert job['host'] == 'spare' and job['item'] == 'it-1'
    comments, events = [], []
    _, problems = eph.finish(root, job['name'], 'done', 'fixture result', 'report',
                             persist_event=lambda **kw: events.append(kw),
                             comment=lambda item, text: comments.append((item, text)),
                             schedule_teardown=lambda name: None, now=time.time() + 20)
    assert not problems
    assert len(comments) == 1 and comments[0][0] == events[0]['item'] == 'it-1'
    assert 'fixture result' in comments[0][1]


@pytest.mark.parametrize('signal', ['relative', '', 42])
def test_refuse_bad_registration(tmp_path, signal):
    (tmp_path / 'shantytown.toml').write_text(
        f'[ephemeral]\nmax_agents=1\nforeground_signal={json.dumps(signal)}\n')
    with pytest.raises(config.ConfigError, match='foreground_signal'):
        config.load(tmp_path)


def test_multislot_registration_refused(tmp_path):
    (tmp_path / 'shantytown.toml').write_text(
        '[ephemeral]\nmax_agents=2\nforeground_signal="/run/foreground.json"\n')
    with pytest.raises(config.ConfigError, match='max_agents'):
        config.load(tmp_path)


@pytest.mark.parametrize('activity', ['gaming', 'heavy_video'])
def test_foreground_change_just_after_poll_yields_whole_scope(tmp_path, activity):
    from shantytown import offload
    path = tmp_path / 'signal'
    publish(path)
    elapsed = 0
    transitions = []

    class Finished(Exception):
        pass

    def tick(seconds):
        nonlocal elapsed
        if not elapsed:
            publish(path, **{activity: True})
        elif elapsed == seconds:
            publish(path, signed_in=False, **{activity: True})
        else:
            raise Finished
        elapsed += seconds

    with pytest.raises(Finished):
        offload.watch(path, 'job.scope', lambda: None, sleep=tick,
                      apply=lambda unit, held: transitions.append((elapsed, unit, held)))
    assert transitions == [(0, 'job.scope', False), (5, 'job.scope', True),
                           (10, 'job.scope', False)]
    assert transitions[1][0] <= 30


def test_idle_client_and_lost_heartbeat(tmp_path):
    from shantytown import offload
    path = tmp_path / 'signal'
    assert offload.busy(path)
    path.write_text('{"signed_in":true,"steam_running":true,"gaming":false,"heavy_video":false}')
    stamp = path.stat().st_mtime
    assert not offload.busy(path, now=stamp)
    assert offload.busy(path, now=stamp + 15)
    assert offload.busy(path, now=stamp - 1)
    for invalid in ('{', '[]', '{}', '{"signed_in":true,"gaming":0,"heavy_video":false}'):
        path.write_text(invalid)
        assert offload.busy(path)


def test_priority_and_freezer_precede_launch(tmp_path, monkeypatch):
    from shantytown import offload
    path = tmp_path / 'signal'
    publish(path)
    panes = SimpleNamespace(pane_pid=lambda session: '42')
    calls = []
    monkeypatch.setattr(offload.sys, 'platform', 'linux')
    monkeypatch.setattr(offload.os, 'setpriority', lambda _, pid, n: calls.append((pid, n)))
    monkeypatch.setattr(offload.os, 'getpriority', lambda *_: 10 if calls else 0)
    monkeypatch.setattr(offload, 'control', lambda scope, value: calls.append((scope, value)))
    monkeypatch.setattr(offload.panemem, 'resolve_pane_scope', lambda _: (None, 'shared'))
    with pytest.raises(ValueError, match='shared'):
        offload.prepare(path, panes, 'session')
    assert not calls
    scope = 'tmux-spawn-42.scope'
    monkeypatch.setattr(offload.panemem, 'resolve_pane_scope', lambda _: (scope, 'ok'))
    offload.prepare(path, panes, 'session', run=lambda argv, **kw: calls.append(argv))
    assert calls[:3] == [(42, 10), (scope, True), (scope, False)]
    assert '--property=BindsTo=' + scope in calls[3]
    assert '--service-type=notify' in calls[3]


def test_busy_peer_holds_ticket_across_drain(store, monkeypatch):
    monkeypatch.setattr(cli, '_spawn_item_state', lambda *a: 'open')
    root, _, launches = store
    signal = register(root)
    publish(signal, gaming=True)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    [queued] = eph.tickets(root)
    assert _st(root, '--drain') == cli.OK
    [still] = eph.tickets(root)
    assert still['id'] == queued['id'] and not still.get('claimed_at')
    assert not launches and not eph.live(root)
    publish(signal)
    assert _st(root, '--drain') == cli.OK
    assert len(launches) == 1 and not eph.tickets(root)


def test_launch_stops_before_runtime_when_signal_goes_busy(launch, tmp_path):
    (tmp_path / 'shantytown.toml').write_text('[ephemeral]\nmax_agents=1\n')
    signal = register(tmp_path)
    publish(signal, heavy_video=True)
    assert launch() == cli.REFUSED
    assert 'foreground busy' in launch.args._startup_failure


def test_example_peers_match_the_shared_admission_owner(tmp_path):
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / 'docs/multi-host.md').read_text()
    _, primary, secondary = text.split('## Single-job offload peer')[1].split('```toml\n')
    p = tmp_path / 'shantytown.toml'
    p.write_text('[host]\nname="controller"\n' + primary.split('```')[0])
    controller = config.load(tmp_path)
    p.write_text(secondary.split('```')[0])
    worker = config.load(tmp_path)
    assert controller.host_peers[worker.host_name].root == '/opt/crew/store'
    assert worker.host_admission_owner == controller.host_name
    assert worker.host_peers[controller.host_name].ssh == 'worker@controller.example'
    assert worker.ephemeral.max_agents == 1 and not worker.ephemeral.recruit


def test_policy_removal_during_admission_cannot_launch_unprotected(launch):
    launch.args._spawn_foreground_signal = '/run/fixture.json'
    assert launch() == cli.REFUSED
    assert 'foreground policy changed' in launch.args._startup_failure


def test_control_bounds_each_scope_operation(monkeypatch):
    from shantytown import offload
    calls = []
    monkeypatch.setattr(offload.subprocess, 'run',
                        lambda argv, **kw: calls.append((argv, kw)))
    for state in (True, False):
        offload.control('tmux-spawn-1.scope', state)
    for (argv, options), verb in zip(calls, ['freeze', 'thaw'], strict=True):
        assert argv == ['systemctl', '--user', verb, 'tmux-spawn-1.scope']
        assert options['check']
        assert offload.MAX_AGE + offload.POLL + options['timeout'] <= 30
