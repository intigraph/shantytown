"""Exercise the name lint through its public script in an isolated repository."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'lint-names.py'


@pytest.fixture
def repo(tmp_path):
    subprocess.run(['git', 'init', '--quiet', str(tmp_path)], check=True)
    return tmp_path


def track(repo, name, content):
    (repo / name).write_text(content)
    subprocess.run(['git', 'add', '--', name], cwd=repo, check=True)


def run(repo, *args, **settings):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('ST_NAME_')}
    env.update(settings)
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo,
                          env=env, capture_output=True, text=True)


def test_empty_is_explicit_skip(repo):
    result = run(repo)
    assert result.returncode == 0
    assert 'SKIP:' in result.stdout


def test_refuses_tracked_content_without_echoing_it(repo):
    track(repo, 'notes.txt', 'safe\nPRIVATE.example secret text\n')
    (repo / 'untracked.txt').write_text('private.example')
    result = run(repo, ST_NAME_DENYLIST=r'private\.example')
    assert result.returncode == 1
    assert "'notes.txt':2:" in result.stdout
    assert 'secret text' not in result.stdout
    assert 'untracked.txt' not in result.stdout


def test_benign_and_untracked_pass(repo):
    track(repo, 'notes.txt', 'public.example\n')
    (repo / 'untracked.txt').write_text('private.example')
    assert run(repo, ST_NAME_DENYLIST='private').returncode == 0


def test_file_configuration_and_fixture_allowlist(repo):
    track(repo, 'fixture.txt', 'private.example\n')
    deny = repo / 'deny'
    deny.write_text('# comment\nprivate\\.example\n')
    allow = repo / 'allow'
    allow.write_text('# deliberate fixture\nfixture.txt\n')
    assert run(repo, '--denylist', str(deny)).returncode == 1
    result = run(repo, ST_NAME_DENYLIST_FILE=str(deny), ST_NAME_ALLOWLIST_FILE=str(allow))
    assert result.returncode == 0
    assert '1 allowlisted' in result.stdout
    track(repo, 'ordinary.txt', 'private.example')
    assert run(repo, '--denylist', str(deny), '--allowlist', str(allow)).returncode == 1


@pytest.mark.parametrize('settings', [
    {'ST_NAME_DENYLIST': '['},
    {'ST_NAME_DENYLIST_FILE': '/does-not-exist'},
    {'ST_NAME_DENYLIST': 'private', 'ST_NAME_ALLOWLIST_FILE': '/does-not-exist'},
])
def test_invalid_configuration_fails(repo, settings):
    assert run(repo, **settings).returncode == 2


def test_paths_and_symlink_targets_are_checked(repo):
    track(repo, 'private.txt', 'safe')
    assert run(repo, ST_NAME_DENYLIST='private').returncode == 1
    (repo / 'private.txt').unlink()
    subprocess.run(['git', 'rm', '--cached', 'private.txt'], cwd=repo, check=True)
    (repo / 'link').symlink_to('private-target')
    subprocess.run(['git', 'add', 'link'], cwd=repo, check=True)
    assert run(repo, ST_NAME_DENYLIST='private').returncode == 1


def test_missing_tracked_file_is_error(repo):
    track(repo, 'notes.txt', 'safe')
    (repo / 'notes.txt').unlink()
    assert run(repo, ST_NAME_DENYLIST='private').returncode == 2


@pytest.mark.parametrize(('baseline', 'status'), [('1', 1), ('2', 0), ('3', 0)])
def test_baseline_threshold(repo, baseline, status):
    track(repo, 'notes.txt', 'FAKE_CREW_NAME first\nFAKE_CREW_NAME second\n')
    result = run(repo, ST_NAME_DENYLIST='FAKE_CREW_NAME', ST_NAME_LINT_BASELINE=baseline)
    assert result.returncode == status
    assert f'matches 2, baseline {baseline}' in result.stdout
    assert ('lower the baseline to 2' in result.stdout) == (baseline == '3')
    assert 'FAKE_CREW_NAME' not in result.stdout


@pytest.mark.parametrize('baseline', ['', '0'])
def test_zero_baseline_rejects_planted_name(repo, baseline):
    track(repo, 'notes.txt', 'FAKE_CREW_NAME\n')
    assert run(repo, ST_NAME_DENYLIST='FAKE_CREW_NAME',
               ST_NAME_LINT_BASELINE=baseline).returncode == 1


@pytest.mark.parametrize('baseline', ['-1', '1.5', 'bad', ' 2', '+2'])
def test_invalid_baseline_fails_closed(repo, baseline):
    track(repo, 'notes.txt', 'safe\n')
    result = run(repo, ST_NAME_DENYLIST='FAKE_CREW_NAME', ST_NAME_LINT_BASELINE=baseline)
    assert result.returncode == 2
    assert baseline not in result.stderr


def test_baseline_preserves_unconfigured_skip(repo):
    result = run(repo, ST_NAME_LINT_BASELINE='5')
    assert result.returncode == 0
    assert 'SKIP:' in result.stdout


ALLOWLIST = SCRIPT.parents[1] / '.github' / 'name-lint-allowlist.txt'


def test_ci_allowlist_never_exempts_product_source(repo):
    # CI passes this allowlist; a glob broad enough to cover the package
    # would let an environment-specific name into st source silently.
    (repo / 'shantytown').mkdir()
    (repo / 'docs').mkdir()
    track(repo, 'docs/quoted.md', 'FAKE_CREW_HOST quoted\n')
    assert run(repo, ST_NAME_DENYLIST='FAKE_CREW_HOST',
               ST_NAME_ALLOWLIST_FILE=str(ALLOWLIST)).returncode == 0
    track(repo, 'shantytown/settings.py', 'HOST = "FAKE_CREW_HOST.internal"\n')
    result = run(repo, ST_NAME_DENYLIST='FAKE_CREW_HOST',
                 ST_NAME_ALLOWLIST_FILE=str(ALLOWLIST))
    assert result.returncode == 1
    assert "'shantytown/settings.py':1: matches denylist" in result.stdout
    assert '1 allowlisted, 1 matches' in result.stdout
