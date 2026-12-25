"""The BEFORE window: an explicit baseline that can fail a watch, offline."""
import copy
import json
import urllib.parse
from pathlib import Path

import pytest

from shantytown.watch_program import (BeforeSample, Observation, WatchRefused, WatchSpec,
                                      compare_windows, evaluate_watch)
from shantytown.watch_replay import load_spec, replay
from shantytown.watch_runner import RunnerConfig, run
from shantytown.watch_sampler import QuerySet, sample_before

BEFORE_GRID = [700, 760, 820, 880]
AFTER_GRID = [1000, 1060, 1120, 1180]
WATCH = {'version': 1, 'run_id': 'run-1', 'source_digest': 'b' * 64,
         'deployment_receipt': 'receipt-1', 'identity': 'rev-1',
         'start': 1000, 'window_seconds': 180, 'sample_seconds': 60,
         'maximum': {'error_rate': 0.9, 'p99': 5}}
WINDOW = {'start': 700, 'window_seconds': 180, 'maximum_increase': {'error_rate': 0.1}}


def spec_value(**window):
    return dict(copy.deepcopy(WATCH), before=dict(copy.deepcopy(WINDOW), **window))


def spec(**window):
    return WatchSpec.validate(spec_value(**window))


def before(values):
    return [BeforeSample(at, {} if v is None else {'error_rate': v})
            for at, v in zip(BEFORE_GRID, values)]


def after(values, p99=1):
    return [Observation(at, 'rev-1', {'p99': p99} if v is None else {'error_rate': v, 'p99': p99})
            for at, v in zip(AFTER_GRID, values)]


def judge(b, a, now=1180, **window):
    return evaluate_watch(spec(**window), a, now=now, activation='ACTIVE', before=b)


class World:
    """A fake clock, Prometheus and probes. `values` maps (metric, instant)."""

    def __init__(self, now=1000, values=None, identities=None, die_at=None):
        self.now, self.values = now, values or {}
        self.identities, self.die_at = identities or {}, die_at
        self.asked = []

    def sleep(self, seconds):
        self.now += seconds

    def fetch(self, url, timeout):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        name, at = query['query'][0], int(query['time'][0])
        if at == self.die_at:
            raise KeyboardInterrupt
        self.asked.append((name, at))
        value = self.values.get((name, at), '0.2')
        if value is None:
            raise OSError('unreachable')
        return json.dumps({'status': 'success', 'data': {
            'resultType': 'scalar', 'result': [at, value]}}).encode()

    def probe(self, argv):
        return self.identities.get(self.now, 'rev-1') if argv == ('identity',) else 'ACTIVE'

    def run(self, state_dir, value=None, digest='c' * 64, **extra):
        config = RunnerConfig({'version': 1, 'spec': value or spec_value(),
                               'queries': {'error_rate': 'error_rate', 'p99': 'p99'},
                               'prometheus_url': 'http://prometheus.invalid',
                               'identity_argv': ['identity'], 'activation_argv': ['activation'],
                               'timeout_seconds': 5}, digest)
        return run(config, state_dir, clock=lambda: self.now, sleep=self.sleep,
                   probe=self.probe, fetch=self.fetch, **extra)


# --- specification -------------------------------------------------------

def test_a_spec_without_a_before_window_is_unchanged():
    old = WatchSpec.validate(WATCH)
    assert old.before is None
    assert compare_windows(old, [], after([.8] * 4)) == ()
    assert evaluate_watch(old, after([.8] * 4), now=1180, activation='ACTIVE').safety == 'PASS'


def test_the_before_window_is_explicit_and_includes_its_own_end():
    assert list(spec().before.grid()) == BEFORE_GRID
    assert spec(window_seconds=100).before.grid() == (700, 760, 800)


@pytest.mark.parametrize('start, accepted', [(819, True), (820, False), (900, False)])
def test_before_must_end_strictly_before_the_watch_starts(start, accepted):
    if accepted:
        assert spec(start=start).before.end == 999
    else:
        with pytest.raises(WatchRefused, match='must end before'):
            spec(start=start)


@pytest.mark.parametrize('bad', [
    {'start': 0}, {'start': True}, {'start': 700.0}, {'window_seconds': 59}, {'window_seconds': 86401},
    {'maximum_increase': {}}, {'maximum_increase': {'unlimited': .1}},
    {'maximum_increase': {'error_rate': -1}}, {'maximum_increase': {'error_rate': float('nan')}},
    {'maximum_increase': [['error_rate', .1]]}, {'sample_seconds': 30},
])
def test_malformed_before_windows_are_refused(bad):
    with pytest.raises(WatchRefused):
        spec(**bad)


@pytest.mark.parametrize('window', [None, {}, [], {'start': 700, 'window_seconds': 180}])
def test_a_named_but_incomplete_before_window_is_refused_not_ignored(window):
    with pytest.raises(WatchRefused):
        WatchSpec.validate(dict(WATCH, before=window))


# --- comparison ----------------------------------------------------------

def test_a_rise_over_the_limit_is_a_breach_although_every_absolute_limit_holds():
    result = judge(before([.2] * 4), after([.31] * 4))
    assert result.safety == 'BREACH'
    assert result.reasons == ('bound exceeded: increase over BEFORE: error_rate',)
    # The same AFTER evidence passes when only the absolute limits are asked for.
    assert evaluate_watch(WatchSpec.validate(WATCH), after([.31] * 4), now=1180,
                          activation='ACTIVE').safety == 'PASS'


@pytest.mark.parametrize('base, value, safety', [
    (.7, .8, 'PASS'),        # exactly the limit; binary floats make it 0.10000000000000009
    (.7, .8000001, 'BREACH'),
    (.7, .7, 'PASS'),
    (.7, .1, 'PASS'),        # a fall is never a breach
    (0, .1, 'PASS'),
])
def test_the_limit_itself_is_allowed_and_anything_above_is_not(base, value, safety):
    assert judge(before([base] * 4), after([value] * 4)).safety == safety


def test_window_means_are_compared_so_one_spike_is_diluted():
    row, = compare_windows(spec(), before([.1, .1, .1, .3]), after([.1, .1, .1, .5]))
    assert (row.before_mean, row.after_mean, row.verdict) == (.15, .2, 'WITHIN')


@pytest.mark.parametrize('missing', range(4))
def test_any_one_missing_before_sample_is_unknown_never_a_pass(missing):
    values = [.2] * 4
    values[missing] = None
    result = judge(before(values), after([.2] * 4))
    assert result.safety == 'UNKNOWN'
    assert result.reasons == ('BEFORE coverage incomplete: error_rate',)


@pytest.mark.parametrize('rows', [
    None, [], before([.2] * 3), before([.2] * 4)[::-1], before([.2] * 4) + before([.2]),
    before([.2, .2, .2, float('nan')]), before([.2, .2, .2, -1]), before([.2, .2, .2, True]),
])
def test_absent_reordered_duplicate_or_invalid_before_evidence_is_unknown(rows):
    assert judge(rows, after([.2] * 4)).safety == 'UNKNOWN'


def test_a_missing_after_sample_is_unknown():
    result = judge(before([.2] * 4), after([.2, None, .2, .2]))
    assert result.safety == 'UNKNOWN'
    assert 'AFTER coverage incomplete: error_rate' in result.reasons


def test_an_absolute_breach_survives_a_missing_baseline():
    assert judge(before([None] * 4), after([.95])).safety == 'BREACH'


def test_a_measured_rise_survives_another_metric_without_a_baseline():
    result = judge(before([.2] * 4), after([.4] * 4),
                   maximum_increase={'error_rate': .1, 'p99': 1})
    assert result.safety == 'BREACH'
    assert 'BEFORE coverage incomplete: p99' in result.reasons


def test_an_unfinished_after_window_is_not_compared():
    row, = compare_windows(spec(), before([.2] * 4), after([.8] * 3))
    assert (row.after_mean, row.verdict) == (None, 'NOT_EVALUATED')
    assert judge(before([.2] * 4), after([.8] * 3), now=1120).safety == 'OBSERVING'


def test_before_evidence_the_spec_never_asked_for_is_refused():
    with pytest.raises(WatchRefused):
        evaluate_watch(WatchSpec.validate(WATCH), after([.2] * 4), now=1180,
                       activation='ACTIVE', before=before([.2] * 4))


# --- sampling and running ------------------------------------------------

def test_only_before_grid_points_can_be_sampled():
    queries = QuerySet.validate(spec(), {'error_rate': 'error_rate', 'p99': 'p99'})
    for at in (699, 1000):
        with pytest.raises(WatchRefused):
            sample_before(spec(), queries, at, base_url='http://prometheus.invalid')
    with pytest.raises(WatchRefused):
        sample_before(WatchSpec.validate(WATCH), queries, 700, base_url='http://prometheus.invalid')


def test_the_runner_samples_before_first_with_compared_metrics_only(tmp_path):
    world = World()
    report = world.run(tmp_path)
    assert world.asked[:4] == [('error_rate', at) for at in BEFORE_GRID]
    assert [at for name, at in world.asked[4:] if name == 'p99'] == AFTER_GRID
    assert report['result']['safety'] == 'PASS'
    assert report['before'] == {'samples': 4, 'grid': 4, 'comparison': [
        {'metric': 'error_rate', 'maximum_increase': .1, 'before_mean': .2,
         'after_mean': .2, 'verdict': 'WITHIN'}]}


def test_the_runner_waits_for_a_before_window_still_in_progress(tmp_path):
    world = World(now=750)
    assert world.run(tmp_path)['result']['safety'] == 'PASS'
    assert world.now == 1180


def test_the_runner_reports_a_rise_and_executes_nothing(tmp_path):
    report = World(values={('error_rate', at): '0.4' for at in AFTER_GRID}).run(tmp_path)
    assert report['result']['safety'] == 'BREACH'
    assert report['before']['comparison'][0]['verdict'] == 'EXCEEDED'
    assert report['actions_executed'] == report['jobs_launched'] == []
    assert 'breach_handling' not in report


def test_an_unread_before_sample_stays_unknown_and_a_restart_does_not_ask_again(tmp_path):
    assert World(values={('error_rate', 760): None}).run(tmp_path)['result']['safety'] == 'UNKNOWN'
    again = World(now=5000)
    report = again.run(tmp_path)
    assert again.asked == []
    assert report['result']['safety'] == 'UNKNOWN'
    assert 'BEFORE coverage incomplete: error_rate' in report['result']['reasons']


@pytest.mark.parametrize('die_at', BEFORE_GRID + AFTER_GRID)
def test_a_run_killed_at_any_point_resumes_to_the_uninterrupted_result(tmp_path, die_at):
    values = {('error_rate', at): v for at, v in zip(
        BEFORE_GRID + AFTER_GRID, ('0.1', '0.2', '0.3', '0.4', '0.3', '0.35', '0.3', '0.2'))}
    whole = World(values=values)
    expected = whole.run(tmp_path / 'whole')
    first = World(values=values, die_at=die_at)
    with pytest.raises(KeyboardInterrupt):
        first.run(tmp_path / 'killed')
    second = World(now=5000, values=values)
    assert second.run(tmp_path / 'killed') == expected
    assert first.asked + second.asked == whole.asked  # nothing repeated or skipped
    assert ((tmp_path / 'killed/state.json').read_bytes()
            == (tmp_path / 'whole/state.json').read_bytes())


def test_a_restart_keeps_the_retained_baseline_when_history_changed(tmp_path):
    first = World(identities={1060: None})
    assert first.run(tmp_path)['next_sample_at'] == 1060
    second = World(now=5000, values={('error_rate', at): '0.0' for at in BEFORE_GRID})
    report = second.run(tmp_path)
    assert report['before']['comparison'][0]['before_mean'] == .2
    assert not {at for _, at in second.asked} & set(BEFORE_GRID)


@pytest.mark.parametrize('edit', [
    lambda s: s.pop('before'),
    lambda s: s['before'].pop(),                    # AFTER samples need a finished BEFORE
    lambda s: s['before'][0].update(at=701),
    lambda s: s['before'][0].update(identity='x'),
    lambda s: s.update(before={}),
])
def test_edited_before_state_is_refused(tmp_path, edit):
    World().run(tmp_path)
    path = tmp_path / 'state.json'
    state = json.loads(path.read_text())
    edit(state)
    path.write_text(json.dumps(state))
    with pytest.raises(WatchRefused):
        World().run(tmp_path)


def test_a_config_without_before_keeps_its_state_and_report_shape(tmp_path):
    report = World().run(tmp_path, value=copy.deepcopy(WATCH))
    state = json.loads((tmp_path / 'state.json').read_text())
    assert report['result']['safety'] == 'PASS'
    assert set(state) == {'schema', 'run_id', 'source_digest', 'config_sha256', 'samples'}
    assert 'before' not in report
    state['before'] = []
    (tmp_path / 'state.json').write_text(json.dumps(state))
    with pytest.raises(WatchRefused):
        World().run(tmp_path, value=copy.deepcopy(WATCH))


# --- offline replay ------------------------------------------------------

def envelope(**changes):
    value = {'version': 1, 'run_id': 'run-1', 'source_digest': 'b' * 64,
             'deployment_receipt': 'receipt-1', 'now': 1180, 'activation': 'ACTIVE',
             'before': [{'at': at, 'metrics': {'error_rate': .2}} for at in BEFORE_GRID],
             'samples': [{'at': at, 'identity': 'rev-1', 'metrics': {'error_rate': .4, 'p99': 1}}
                         for at in AFTER_GRID]}
    return dict(value, **changes)


def test_replay_compares_the_same_evidence_offline():
    report = replay(spec(), envelope())
    assert report['result']['safety'] == 'BREACH'
    assert report['before']['comparison'][0]['verdict'] == 'EXCEEDED'


def test_replay_requires_before_exactly_when_the_spec_does():
    value = envelope()
    with pytest.raises(WatchRefused):
        replay(WatchSpec.validate(WATCH), value)
    del value['before']
    with pytest.raises(WatchRefused):
        replay(spec(), value)
    with pytest.raises(WatchRefused):
        replay(spec(), envelope(before=[{'at': 700, 'identity': 'x', 'metrics': {}}]))


def test_a_toml_before_table_uses_the_same_validator(tmp_path):
    example = Path(__file__).resolve().parents[1] / 'docs/examples/watch/watch.toml'
    path = tmp_path / 'watch.toml'
    path.write_text(example.read_text() + '\n[before]\nstart = 800\nwindow_seconds = 100\n'
                    '[before.maximum_increase]\np99_seconds = 0.5\n')
    assert load_spec(path).before.grid() == (800, 845, 890, 900)
