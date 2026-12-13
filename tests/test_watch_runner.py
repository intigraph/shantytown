import json
import subprocess
import urllib.parse

import pytest

from shantytown.watch_program import WatchRefused
from shantytown.watch_runner import RunnerConfig, main, run, run_probe

DIGEST = 'b' * 64
START = 1000


def config_value(**overrides):
    value = {'version': 1,
             'spec': {'version': 1, 'run_id': 'run-1', 'source_digest': DIGEST,
                      'deployment_receipt': 'receipt-1', 'identity': 'rev-1',
                      'start': START, 'window_seconds': 180, 'sample_seconds': 60,
                      'maximum': {'error_rate': 0.05}},
             'queries': {'error_rate': 'sum(rate(errors_total[5m]))'},
             'prometheus_url': 'http://prometheus.invalid:9090',
             'identity_argv': ['identity-probe'],
             'activation_argv': ['activation-probe'],
             'timeout_seconds': 5}
    value.update(overrides)
    return value


def make_config(**overrides):
    return RunnerConfig(config_value(**overrides), 'c' * 64)


class World:
    """A fake clock, Prometheus and probes. sleep advances the clock."""

    def __init__(self, now=START, values=None, identities=None, activation='ACTIVE'):
        self.now = now
        self.values = values or {}
        self.identities = identities or {}
        self.activation = activation
        self.asked = []
        self.slept = 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept += seconds
        self.now += seconds

    def fetch(self, url, timeout):
        at = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)['time'][0])
        self.asked.append(at)
        value = self.values.get(at, '0.01')
        return json.dumps({'status': 'success', 'data': {'resultType': 'vector',
                           'result': [{'value': [at, value]}]}}).encode()

    def probe(self, argv):
        if argv[0] == 'identity-probe':
            return self.identities.get(self.now, 'rev-1') if self.identities is not None else 'rev-1'
        return self.activation

    def run(self, config, state_dir):
        return run(config, state_dir, clock=self.clock, sleep=self.sleep,
                   probe=self.probe, fetch=self.fetch)


def test_a_clean_window_runs_to_its_end_and_passes(tmp_path):
    world = World()
    report = world.run(make_config(), tmp_path)
    assert report['result']['safety'] == 'PASS'
    assert report['result']['activation'] == 'ACTIVE'
    assert world.asked == [1000, 1060, 1120, 1180]
    assert report['samples'] == report['grid'] == 4
    assert report['actions_executed'] == [] and report['jobs_launched'] == []
    assert json.loads((tmp_path / 'result.json').read_text())['result']['safety'] == 'PASS'


def test_a_breach_stops_the_run_early(tmp_path):
    world = World(values={1060: '0.9'})
    report = world.run(make_config(), tmp_path)
    assert report['result']['safety'] == 'BREACH'
    assert world.asked == [1000, 1060]
    assert report['next_sample_at'] is None


def test_a_changed_identity_supersedes_the_run(tmp_path):
    world = World(identities={1060: 'rev-2'})
    report = world.run(make_config(), tmp_path)
    assert report['result']['safety'] == 'SUPERSEDED'


def test_an_unreadable_identity_stops_unknown_and_a_restart_resumes_on_the_original_grid(tmp_path):
    first = World(identities={1060: None})
    report = first.run(make_config(), tmp_path)
    assert report['result']['safety'] == 'UNKNOWN'
    assert 'deployment identity unreadable' in report['result']['reasons']
    assert report['next_sample_at'] == 1060
    assert first.asked == [1000]
    # Restarted later: the missed points are sampled at their own instants,
    # the first point is not taken again, and the clock never restarts.
    second = World(now=1150)
    report = second.run(make_config(), tmp_path)
    assert second.asked == [1060, 1120, 1180]
    assert report['result']['safety'] == 'PASS'
    assert report['samples'] == 4


def test_a_start_after_the_window_samples_every_point_without_sleeping(tmp_path):
    world = World(now=5000)
    report = world.run(make_config(), tmp_path)
    assert world.slept == 0
    assert world.asked == [1000, 1060, 1120, 1180]
    assert report['result']['safety'] == 'PASS'


def test_an_unreadable_activation_probe_is_unknown_not_active(tmp_path):
    world = World(activation=None)
    report = world.run(make_config(), tmp_path)
    assert report['result']['activation'] == 'UNKNOWN'
    assert report['result']['improvement'] == 'NOT_EVALUATED'


def test_state_from_a_different_config_is_refused(tmp_path):
    World(identities={1060: None}).run(make_config(), tmp_path)
    other = RunnerConfig(config_value(), 'd' * 64)
    with pytest.raises(WatchRefused):
        World().run(other, tmp_path)


def test_state_off_the_grid_is_refused(tmp_path):
    World(identities={1060: None}).run(make_config(), tmp_path)
    state = json.loads((tmp_path / 'state.json').read_text())
    state['samples'][0]['at'] = 1001
    (tmp_path / 'state.json').write_text(json.dumps(state))
    with pytest.raises(WatchRefused):
        World().run(make_config(), tmp_path)


@pytest.mark.parametrize('bad', [
    {'identity_argv': 'identity-probe'},
    {'identity_argv': []},
    {'activation_argv': ['ok', '']},
    {'timeout_seconds': 0},
    {'queries': {'other': 'up'}},
])
def test_bad_runner_configs_are_refused(bad):
    with pytest.raises(WatchRefused):
        make_config(**bad)


def fake_run(stdout=b'rev-1\n', returncode=0, error=None):
    def runner(argv, **kwargs):
        if error:
            raise error
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=b'')
    return runner


@pytest.mark.parametrize('runner, expected', [
    (fake_run(), 'rev-1'),
    (fake_run(returncode=1), None),
    (fake_run(stdout=b'a\nb\n'), None),
    (fake_run(stdout=b''), None),
    (fake_run(stdout=b'x' * 300), None),
    (fake_run(stdout=b'\xff\xfe'), None),
    (fake_run(error=subprocess.TimeoutExpired('p', 10)), None),
    (fake_run(error=FileNotFoundError('p')), None),
])
def test_probe_output_must_be_one_clean_line(runner, expected):
    assert run_probe(['p'], runner=runner) == expected


def test_main_refuses_a_bad_config_with_exit_2(tmp_path, capsys):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(config_value(version=2)))
    assert main(['--config', str(path), '--state-dir', str(tmp_path / 's')]) == 2
    assert 'refused' in json.loads(capsys.readouterr().out)
