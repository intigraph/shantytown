"""An installed push guard refuses when its patterns file is unusable.

The guard used to fail open with a warning when the file was absent. After its
default path moved, a host that kept the file at the old path pushed to a public
remote unscanned while the guard printed NOT CONFIGURED and exited 0. Each case
runs the real hook against a disposable bare remote with fixture names only.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

GUARD = Path(__file__).resolve().parents[1] / 'scripts' / 'pre-push-scrub-guard.sh'
INSTALLER = GUARD.with_name('install-scrub-guard.sh')
ZERO = '0' * 40
# Read from the guard, not repeated here: the old default is the guard's own fact.
LEGACY = re.search(r'^CONF_LEGACY="\$HOME/([^"]+)"$', GUARD.read_text(), re.M).group(1)
PATTERNS = 'internal_host_re=forge\\.invalid\npatterns=[a-z0-9-]+\\.invalid\\b\n'


def _git(*args, cwd, env):
    return subprocess.run(['git', *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def push(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('GIT_', 'SCRUB_', 'XDG_CONFIG_HOME'))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
               GIT_TERMINAL_PROMPT='0')
    remote = tmp_path / 'pub.git'
    _git('init', '-q', '--bare', str(remote), cwd=tmp_path, env=env)
    work = tmp_path / 'w'
    _git('init', '-q', str(work), cwd=tmp_path, env=env)
    for key, value in [('user.name', 'fixture'), ('user.email', 'fixture@example.invalid'),
                       ('core.hooksPath', os.devnull)]:
        _git('config', key, value, cwd=work, env=env)

    def run(content='clean text\n', patterns_file=None, extra_env=None):
        (work / 'note.txt').write_text(content)
        _git('add', 'note.txt', cwd=work, env=env)
        _git('commit', '-qm', 'fixture change', cwd=work, env=env)
        sha = _git('rev-parse', 'HEAD', cwd=work, env=env)
        run_env = dict(env, **(extra_env or {}))
        if patterns_file is not None:
            run_env['SCRUB_PATTERNS_FILE'] = str(patterns_file)
        return subprocess.run(['bash', str(GUARD), 'origin', str(remote)], cwd=work, env=run_env,
                              input=f'refs/heads/feat {sha} refs/heads/feat {ZERO}\n',
                              capture_output=True, text=True, timeout=120)

    run.home = home
    run.tmp = tmp_path
    run.env = env
    return run


def _refused(result, *names):
    assert result.returncode != 0, result.stderr
    lines = [line for line in result.stderr.splitlines() if 'REFUSED' in line]
    assert len(lines) == 1, result.stderr
    for name in names:
        assert name in lines[0], lines[0]
    return lines[0]


def test_missing_patterns_file_refuses_naming_path_and_key(push):
    missing = push.tmp / 'absent.conf'
    _refused(push(patterns_file=missing), str(missing), 'SCRUB_PATTERNS_FILE')


def test_default_path_missing_refuses_naming_the_default(push):
    default = push.home / '.config' / 'shantytown' / 'scrub-patterns.conf'
    _refused(push(), str(default), 'SCRUB_PATTERNS_FILE')


def test_empty_patterns_file_refuses(push):
    empty = push.tmp / 'empty.conf'
    empty.write_text('')
    _refused(push(patterns_file=empty), str(empty), 'SCRUB_PATTERNS_FILE')


def test_file_without_patterns_line_refuses(push):
    partial = push.tmp / 'partial.conf'
    partial.write_text('internal_host_re=forge\\.invalid\n')
    _refused(push(patterns_file=partial), str(partial), 'SCRUB_PATTERNS_FILE')


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads a mode-000 file')
def test_unreadable_patterns_file_refuses(push):
    locked = push.tmp / 'locked.conf'
    locked.write_text(PATTERNS)
    locked.chmod(0)
    try:
        _refused(push(patterns_file=locked), str(locked), 'SCRUB_PATTERNS_FILE', 'unreadable')
    finally:
        locked.chmod(0o600)


def test_explicit_off_allows_and_says_so(push):
    off = push.tmp / 'off.conf'
    off.write_text('scrub=off\n')
    result = push('talks to db.example.invalid\n', patterns_file=off)
    assert result.returncode == 0, result.stderr
    assert 'explicitly off' in result.stderr
    assert 'REFUSED' not in result.stderr


def test_file_only_at_old_default_refuses_naming_both_paths(push):
    old = push.home / LEGACY
    old.parent.mkdir(parents=True)
    old.write_text(PATTERNS)
    new = push.home / '.config' / 'shantytown' / 'scrub-patterns.conf'
    _refused(push(), str(old), str(new), 'SCRUB_PATTERNS_FILE')


def test_planted_match_is_refused_and_clean_push_allowed(push):
    conf = push.tmp / 'patterns.conf'
    conf.write_text(PATTERNS)
    clean = push('nothing internal here\n', patterns_file=conf)
    assert clean.returncode == 0, clean.stderr
    assert 'REFUSED' not in clean.stderr
    leak = push('talks to db.example.invalid\n', patterns_file=conf)
    assert leak.returncode != 0, leak.stderr


def test_installer_check_agrees_with_the_guard(push):
    missing = push.tmp / 'absent.conf'
    env = dict(push.env, SCRUB_PATTERNS_FILE=str(missing),
               SCRUB_GUARD_STATE_DIR=str(push.tmp / 'state'),
               SCRUB_GUARD_TEXTFILE=str(push.tmp / 'scrub_guard.prom'),
               SCRUB_GUARD_SOURCE_DIR=str(push.tmp / 'neutral'))
    roots = push.tmp / 'roots'
    roots.mkdir()
    result = subprocess.run(['bash', str(INSTALLER), '--root', str(roots), '--check'],
                            env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode != 0, result.stderr
    assert str(missing) in result.stderr and 'SCRUB_PATTERNS_FILE' in result.stderr
    off = push.tmp / 'off.conf'
    off.write_text('scrub=off\n')
    env['SCRUB_PATTERNS_FILE'] = str(off)
    result = subprocess.run(['bash', str(INSTALLER), '--root', str(roots), '--check'],
                            env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    assert 'explicitly off' in result.stderr


@pytest.mark.skipif(shutil.which('git') is None, reason='needs git')
def test_check_unconfigured_exits_nonzero_when_refused(push):
    env = dict(push.env, SCRUB_PATTERNS_FILE=str(push.tmp / 'absent.conf'))
    result = subprocess.run(['bash', str(GUARD), '--check-unconfigured'], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert 'REFUSED' in result.stderr
