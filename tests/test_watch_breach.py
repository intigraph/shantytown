import json
import subprocess

import pytest

from shantytown.watch_breach import BreachConfig, handle
from shantytown.watch_program import WatchRefused
from shantytown.watch_runner import RunnerConfig
from test_watch_runner import World, config_value

BREACH = {'item': 'aegis-abc.1', 'st': '/usr/local/bin/st',
          'revert': {'how': 'Revert the merge on main and let autopull redeploy the previous revision.',
                     'approval': 'ruling c12 on the parent item'}}


class Commands:
    def __init__(self, comment_rc=0, spawn_rc=0, error=None):
        self.calls, self.comment_rc, self.spawn_rc, self.error = [], comment_rc, spawn_rc, error
        self.briefs = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if self.error:
            raise self.error
        if argv[1:4] == ['work', 'item', 'comment']:
            self.briefs.append(open(argv[argv.index('--file') + 1]).read())
            rc = self.comment_rc
        else:
            rc = self.spawn_rc
        return subprocess.CompletedProcess(argv, rc, stdout='ok', stderr='')

    def spawns(self):
        return [c for c in self.calls if c[1:3] == ['agent', 'spawn']]


def breaching_run(tmp_path, commands, **config_overrides):
    config = RunnerConfig(config_value(breach=BREACH, **config_overrides), 'c' * 64)
    world = World(values={1060: '0.9'})
    return run_with(world, config, tmp_path, commands)


def run_with(world, config, state_dir, commands):
    from shantytown.watch_runner import run
    return run(config, state_dir, clock=world.clock, sleep=world.sleep,
               probe=world.probe, fetch=world.fetch, command_runner=commands)


def test_a_breach_comments_the_approved_revert_then_spawns_one_triage_job(tmp_path):
    commands = Commands()
    report = breaching_run(tmp_path, commands)
    assert report['result']['safety'] == 'BREACH'
    assert report['breach_handling']['state'] == 'SPAWNED'
    assert report['jobs_launched'] == [{'job': 'triage', 'item': 'aegis-abc.1'}]
    assert commands.calls[0][:5] == ['/usr/local/bin/st', 'work', 'item', 'comment', 'aegis-abc.1']
    assert commands.calls[1] == ['/usr/local/bin/st', 'agent', 'spawn', '--ephemeral',
                                 '--job', 'triage', '--item', 'aegis-abc.1']
    brief = commands.briefs[0]
    assert 'PRE-APPROVED REVERT (approval: ruling c12 on the parent item)' in brief
    assert 'Revert the merge on main' in brief
    assert 'normal lane' in brief and 'bound exceeded: error_rate' in brief
    assert report['actions_executed'] == []


def test_a_second_run_of_the_same_watch_never_spawns_again(tmp_path):
    commands = Commands()
    breaching_run(tmp_path, commands)
    again = Commands()
    report = breaching_run(tmp_path, again)
    assert again.calls == []
    assert report['breach_handling']['state'] == 'SPAWNED'


def test_an_intent_without_outcome_is_unknown_and_spawns_nothing(tmp_path):
    (tmp_path / 'breach-intent.json').write_text(json.dumps({'run_id': 'run-1'}))
    commands = Commands()
    report = breaching_run(tmp_path, commands)
    assert commands.calls == []
    assert report['breach_handling']['state'] == 'UNKNOWN'
    assert report['jobs_launched'] == []


def test_a_failed_comment_spawns_nothing_and_is_recorded(tmp_path):
    commands = Commands(comment_rc=1)
    report = breaching_run(tmp_path, commands)
    assert commands.spawns() == []
    assert report['breach_handling']['state'] == 'COMMENT_FAILED'
    assert report['jobs_launched'] == []


def test_a_failed_spawn_is_recorded_not_retried(tmp_path):
    report = breaching_run(tmp_path, Commands(spawn_rc=2))
    assert report['breach_handling']['state'] == 'SPAWN_FAILED'
    again = Commands()
    breaching_run(tmp_path, again)
    assert again.calls == []


def test_an_unrunnable_st_is_recorded(tmp_path):
    report = breaching_run(tmp_path, Commands(error=FileNotFoundError('st')))
    assert report['breach_handling']['state'] == 'COMMENT_FAILED'
    assert report['breach_handling']['comment']['error'] == 'FileNotFoundError'


def test_a_pass_or_a_watch_without_breach_config_spawns_nothing(tmp_path):
    commands = Commands()
    config = RunnerConfig(config_value(breach=BREACH), 'c' * 64)
    report = run_with(World(), config, tmp_path / 'pass', commands)
    assert report['result']['safety'] == 'PASS' and commands.calls == []
    plain = RunnerConfig(config_value(), 'c' * 64)
    report = run_with(World(values={1060: '0.9'}), plain, tmp_path / 'plain', commands)
    assert report['result']['safety'] == 'BREACH'
    assert 'breach_handling' not in report and commands.calls == []


@pytest.mark.parametrize('bad', [
    dict(BREACH, revert={'how': 'x'}),
    dict(BREACH, revert={'how': '', 'approval': 'r'}),
    dict(BREACH, revert={'how': 'x', 'approval': ' '}),
    dict(BREACH, revert={'how': 'x' * 2001, 'approval': 'r'}),
    dict(BREACH, item='not an item'),
    dict(BREACH, st='st'),
    {'item': 'aegis-abc', 'st': '/bin/st'},
])
def test_a_watch_cannot_be_armed_without_a_pre_approved_revert(bad):
    with pytest.raises(WatchRefused):
        BreachConfig(bad)
    with pytest.raises(WatchRefused):
        RunnerConfig(config_value(breach=bad), 'c' * 64)


def test_unknown_top_level_config_keys_are_still_refused():
    with pytest.raises(WatchRefused):
        RunnerConfig(config_value(extra=1), 'c' * 64)


def test_handle_directly_writes_intent_before_any_command(tmp_path):
    seen = []

    def runner(argv, **kwargs):
        seen.append((tmp_path / 'breach-intent.json').exists())
        return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
    report = {'run_id': 'r', 'deployment_receipt': 'd', 'samples': 1, 'grid': 2,
              'result': {'safety': 'BREACH', 'reasons': ['bound exceeded: x']}}
    handle(tmp_path, report, BreachConfig(BREACH), runner=runner)
    assert seen == [True, True]
