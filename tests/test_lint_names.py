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
