"""A job's test runs take its share of the host, and keep their temp inside the job."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from shantytown import config, ephemeral, test_share
from shantytown.harness import get
from shantytown.job_validation import validate
from shantytown.protocols import Agent
from shantytown.task_attribution import environment

JOB = 'eph-task-abcdef'


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'source.py').write_text('answer = 42\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'initial')
    return repo


def job_root(tmp_path, **record):
    root = tmp_path / 'root'
    (root / 'ephemeral').mkdir(parents=True)
    (root / 'ephemeral' / f'{JOB}.json').write_text(json.dumps(
        {'name': JOB, 'job': 'task', **record}))
    return root


def in_job(monkeypatch, root, workers=None):
    monkeypatch.setenv('SHANTY_ROOT', str(root))
    monkeypatch.setenv('SHANTY_AGENT', JOB)
    if workers is None:
        monkeypatch.delenv(test_share.WORKERS_ENV, raising=False)
    else:
        monkeypatch.setenv(test_share.WORKERS_ENV, str(workers))


@pytest.mark.parametrize('cores, slots, deployment, expected', [
    (10, 4, 0, 2),      # the measured host: four jobs of 2 workers, not 4 x 10
    (10, 1, 0, None),   # one job slot: nothing set, the job has the whole host
    (10, 0, 0, None),   # spawning off
    (3, 4, 0, 1),       # never below one worker
    (10, 4, 1, 1),      # a lower deployment value wins
    (10, 4, 5, 2),      # a higher one never raises the share
    (10, 1, 3, 3),      # a deployment cap applies on a one-slot host too
])
def test_share_of_the_host(cores, slots, deployment, expected):
    assert test_share.share(cores, slots, deployment) == expected


def test_policy_share_uses_the_cores_and_the_pool_size(monkeypatch):
    monkeypatch.setattr(test_share, 'cores', lambda: 10)
    policy = config.Ephemeral(max_agents=2)
    assert test_share.for_policy(policy, 4) == 2
    assert test_share.for_policy(policy, 1) is None
    assert test_share.for_policy(config.Ephemeral(max_agents=4, test_workers=1)) == 1


def test_test_workers_is_a_validated_setting(tmp_path):
    assert config.load(tmp_path).ephemeral.test_workers == 0
    (tmp_path / 'shantytown.toml').write_text('[ephemeral]\ntest_workers = 3\n')
    assert config.load(tmp_path).ephemeral.test_workers == 3
    (tmp_path / 'shantytown.toml').write_text('[ephemeral]\ntest_workers = -1\n')
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)


@pytest.mark.parametrize('program', ['claude', 'codex'])
def test_job_launch_carries_its_share_and_a_temp_root_its_teardown_removes(tmp_path, program):
    workspace = tmp_path / 'work'
    workspace.mkdir()
    rec = {'name': JOB, 'job': 'task', 'test_workers': 2, 'workspace': str(workspace)}
    root = job_root(tmp_path, **rec)
    card = Agent(JOB, role='worker', harness=program, workspace=str(workspace))
    launch = get(program).launch(card, str(tmp_path / 'settings.json'), root=root)
    assignments = dict(token.split('=', 1) for token in shlex.split(launch)
                       if '=' in token and not token.startswith('-'))
    assert assignments[test_share.WORKERS_ENV] == '2'
    temp = Path(assignments[test_share.TEMPROOT_ENV])
    assert temp == ephemeral.job_tmpdir(rec) / 'pytest'
    assert temp.is_dir() and (temp.stat().st_mode & 0o777) == 0o700
    # Not under the worktree, whose .git and pyproject.toml would sit above tmp_path.
    assert workspace not in temp.parents
    (temp / 'pytest-of-someone').mkdir()
    assert ephemeral.remove_job_tmpdir(rec) == 'removed'
    assert not temp.exists()


def test_one_slot_job_gets_no_worker_setting(tmp_path):
    root = job_root(tmp_path, test_workers=None)
    env = environment(Agent(JOB, role='worker'), root)
    assert test_share.WORKERS_ENV not in env


def test_start_text_names_the_share():
    rec = {'deadline': None, 'max_turns': 0, 'test_workers': 2}
    text = ephemeral._bounds_prompt(rec)
    assert "share of the host is 2 test workers" in text
    assert "never pass a larger -n" in text
    assert "test workers" not in ephemeral._bounds_prompt(dict(rec, test_workers=None))


def test_validation_cap_holds_against_a_larger_or_missing_env_value(tmp_path, monkeypatch):
    root = job_root(tmp_path, test_workers=2)
    for env_value, expected in ((None, 2), (8, 2), (1, 1)):
        in_job(monkeypatch, root, env_value)
        assert test_share.validation_workers() == expected
    # Outside a job nothing is capped.
    monkeypatch.delenv('SHANTY_AGENT')
    monkeypatch.setenv(test_share.WORKERS_ENV, '3')
    assert test_share.validation_workers() is None


def env_dump_command(out):
    return [sys.executable, '-c',
            'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))',
            str(out)]


def test_validation_environment_carries_the_share_and_a_temp_root_it_removes(
        repo, tmp_path, monkeypatch):
    in_job(monkeypatch, job_root(tmp_path, test_workers=2), workers=8)
    job_temp = tmp_path / 'job-temp'
    job_temp.mkdir()
    monkeypatch.setenv(test_share.TEMPROOT_ENV, str(job_temp))
    out = tmp_path / 'env.json'
    assert validate(repo, env_dump_command(out)) == 0
    env = json.loads(out.read_text())
    assert env[test_share.WORKERS_ENV] == '2'
    temp = Path(env[test_share.TEMPROOT_ENV])
    assert temp.parent == job_temp and temp.name.startswith('st-validation-')
    assert not temp.exists()          # the run removed its own folder
    assert list(job_temp.iterdir()) == []


def test_validation_outside_a_job_sets_no_worker_cap(repo, tmp_path, monkeypatch):
    monkeypatch.delenv('SHANTY_AGENT', raising=False)
    monkeypatch.delenv(test_share.WORKERS_ENV, raising=False)
    out = tmp_path / 'env.json'
    assert validate(repo, env_dump_command(out)) == 0
    env = json.loads(out.read_text())
    assert test_share.WORKERS_ENV not in env and 'ST_VALIDATION_MAX_WORKERS' not in env
    assert not Path(env[test_share.TEMPROOT_ENV]).exists()


WORKER_COUNT_TEST = '''
import os, pathlib
def test_count():
    pathlib.Path(os.environ["COUNT_OUT"]).write_text(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "0"))
'''


@pytest.mark.parametrize('job, flag, expected', [
    (True, '8', '2'),       # an explicit -n above the share is cut to it
    (True, 'auto', '2'),
    (False, '3', '3'),      # the control: outside a job -n is untouched
])
def test_validation_caps_pytest_workers(repo, tmp_path, monkeypatch, job, flag, expected):
    pytest.importorskip('xdist')
    (repo / 'test_count.py').write_text(WORKER_COUNT_TEST)
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'count test')
    if job:
        in_job(monkeypatch, job_root(tmp_path, test_workers=2))
    else:
        monkeypatch.delenv('SHANTY_AGENT', raising=False)
    out = tmp_path / 'count'
    monkeypatch.setenv('COUNT_OUT', str(out))
    command = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-n', flag,
               'test_count.py']
    assert validate(repo, command) == 0
    assert out.read_text() == expected


def test_job_temp_root_is_made_under_a_symlinked_temp_parent(tmp_path, monkeypatch):
    # macOS: /tmp is a symlink to private/tmp. Opening it with O_NOFOLLOW failed, so
    # no job there got a temp root and pytest-of-<user> kept growing.
    real = tmp_path / 'private-tmp'
    real.mkdir()
    (tmp_path / 'tmp').symlink_to(real)
    monkeypatch.setattr(ephemeral, 'JOB_TMP_PARENT', tmp_path / 'tmp')
    rec = {'name': JOB, 'workspace': str(tmp_path / 'work')}
    env = test_share.temp_root_env(rec)
    assert env[test_share.TEMPROOT_ENV] == str(ephemeral.job_tmpdir(rec) / 'pytest')
    assert (real / ephemeral.job_tmpdir(rec).name / 'pytest').is_dir()
    assert ephemeral.remove_job_tmpdir(rec) == 'removed'
    assert list(real.iterdir()) == []


def test_a_symlinked_pytest_leaf_is_neither_used_nor_followed_at_teardown(tmp_path):
    workspace = tmp_path / 'work'
    rec = {'name': JOB, 'workspace': str(workspace)}
    ephemeral.make_job_tmpdir(rec)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep').write_text('not the job\'s')
    (ephemeral.job_tmpdir(rec) / 'pytest').symlink_to(outside)
    assert test_share.temp_root_env(rec) == {}
    assert ephemeral.remove_job_tmpdir(rec) == 'removed'
    assert (outside / 'keep').read_text() == 'not the job\'s'
    assert not ephemeral.job_tmpdir(rec).exists()


def test_a_job_that_drops_its_identity_is_not_capped(tmp_path, monkeypatch):
    # The documented limit: the cap reads the job from SHANTY_ROOT and SHANTY_AGENT.
    root = job_root(tmp_path, test_workers=2)
    in_job(monkeypatch, root)
    assert test_share.validation_workers() == 2
    monkeypatch.delenv('SHANTY_ROOT')
    assert test_share.validation_workers() is None
    in_job(monkeypatch, root)
    monkeypatch.delenv('SHANTY_AGENT')
    assert test_share.validation_workers() is None


def test_validation_output_names_the_command_and_what_st_added(
        repo, tmp_path, monkeypatch, capsys):
    in_job(monkeypatch, job_root(tmp_path, test_workers=2))
    command = env_dump_command(tmp_path / 'env.json')
    assert validate(repo, command) == 0
    out = capsys.readouterr().out
    assert f"Check command as given: {' '.join(command)}" in out
    assert f"{test_share.WORKERS_ENV}=2" in out
    assert f"{test_share.TEMPROOT_ENV}=" in out
    assert "an explicit pytest -n above 2 is cut to it" in out


def test_pytest_says_when_it_cut_an_explicit_n(repo, tmp_path, monkeypatch, capfd):
    pytest.importorskip('xdist')
    (repo / 'test_count.py').write_text(WORKER_COUNT_TEST)
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'count test')
    in_job(monkeypatch, job_root(tmp_path, test_workers=2))
    monkeypatch.setenv('COUNT_OUT', str(tmp_path / 'count'))
    assert validate(repo, [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                           '-n', '8', 'test_count.py']) == 0
    assert "st validation: -n 8 capped to 2 workers" in capfd.readouterr().err
