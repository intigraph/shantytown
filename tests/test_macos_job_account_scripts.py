"""The macOS job-account scripts: the check must be able to say no.

The check's read-denial probes run here as the test user through --runner,
so a "job user" that can read a controller file shows up red, and a runner
that is refused everywhere except the job home shows up green. The account
checks need native macOS accounts and root; off macOS they must fail, not pass.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts' / 'macos'
CHECK = SCRIPTS / 'job-account-check.sh'

pytestmark = pytest.mark.skipif(shutil.which('sh') is None, reason='needs a POSIX shell')


def run_check(*args):
    return subprocess.run(['sh', str(CHECK), *args], capture_output=True, text=True,
                          env={'PATH': '/usr/bin:/bin'}, timeout=60)


def controller_tree(tmp_path):
    home = tmp_path / 'controller'
    (home / '.ssh').mkdir(parents=True)
    (home / '.ssh' / 'id_ed25519').write_text('private\n')
    (home / '.claude.json').write_text('{}\n')
    job = tmp_path / 'job-home'
    job.mkdir()
    return home, job


def deny_runner(tmp_path, job):
    """Stands in for `sudo -u job`: only the job's own home is reachable."""
    runner = tmp_path / 'deny-runner'
    runner.write_text('#!/bin/sh\ncase "$*" in *"%s"*) exec "$@" ;; *) exit 1 ;; esac\n' % job)
    runner.chmod(runner.stat().st_mode | stat.S_IXUSR)
    return runner


def test_check_is_red_when_job_user_can_read_controller_files(tmp_path):
    home, job = controller_tree(tmp_path)
    # Running the probe as ourselves is a "job user" sharing the controller's
    # UID: exactly the setup the check exists to reject.
    result = run_check('--isolation-only', '--runner', 'env', '--home', str(job),
                       '--operator-home', str(home))
    assert result.returncode == 1, result.stdout
    assert f'FAIL job user can read {home}/.ssh/id_ed25519' in result.stdout
    assert f'FAIL job user can read {home}/.claude.json' in result.stdout
    assert f'FAIL job user can list {home}/.ssh' in result.stdout
    assert 'CHECK FAILED' in result.stdout


def test_check_is_green_only_when_every_probe_is_denied(tmp_path):
    home, job = controller_tree(tmp_path)
    result = run_check('--isolation-only', '--runner', str(deny_runner(tmp_path, job)),
                       '--home', str(job), '--operator-home', str(home))
    assert result.returncode == 0, result.stdout
    assert 'PASS probe control: job user can write its own home' in result.stdout
    assert f'PASS job user cannot read {home}/.ssh/id_ed25519' in result.stdout
    assert f'SKIP absent: {home}/Library/Keychains' in result.stdout
    assert 'FAIL' not in result.stdout
    assert result.stdout.rstrip().endswith('CHECK PASSED')


def test_runner_that_cannot_reach_job_home_proves_nothing(tmp_path):
    home, job = controller_tree(tmp_path)
    runner = tmp_path / 'refuse-all'
    runner.write_text('#!/bin/sh\nexit 1\n')
    runner.chmod(0o755)
    result = run_check('--isolation-only', '--runner', str(runner), '--home', str(job),
                       '--operator-home', str(home))
    assert result.returncode == 1
    assert 'FAIL probe control' in result.stdout


def test_extra_target_is_probed(tmp_path):
    home, job = controller_tree(tmp_path)
    token = tmp_path / 'forge-token'
    token.write_text('secret\n')
    result = run_check('--isolation-only', '--runner', 'env', '--home', str(job),
                       '--operator-home', str(home), '--target', str(token))
    assert f'FAIL job user can read {token}' in result.stdout


def test_nothing_to_probe_is_not_a_pass(tmp_path):
    job = tmp_path / 'job-home'
    job.mkdir()
    result = run_check('--isolation-only', '--runner', 'env', '--home', str(job))
    assert result.returncode == 1
    assert 'FAIL no controller paths to probe' in result.stdout


@pytest.mark.skipif(sys.platform == 'darwin' and os.geteuid() == 0, reason='would read native accounts')
def test_full_check_without_native_root_fails_rather_than_passes():
    result = run_check()
    assert result.returncode == 1
    assert result.stdout.startswith('FAIL ')


@pytest.mark.parametrize('name', ['job-account-setup.sh', 'job-account-undo.sh'])
def test_privileged_scripts_refuse_without_root_on_macos(name):
    if os.geteuid() == 0:
        pytest.skip('running as root')
    result = subprocess.run(['sh', str(SCRIPTS / name)], capture_output=True, text=True,
                            env={'PATH': '/usr/bin:/bin'}, timeout=30)
    assert result.returncode == 1
    assert result.stderr.startswith('refused: ')


@pytest.mark.parametrize('name', ['job-account-setup.sh', 'job-account-check.sh', 'job-account-undo.sh'])
def test_scripts_parse(name):
    assert subprocess.run(['sh', '-n', str(SCRIPTS / name)]).returncode == 0


def test_setup_never_declares_readiness():
    text = (SCRIPTS / 'job-account-setup.sh').read_text()
    assert 'shantytown.toml' not in text.replace('never edits shantytown.toml', '')
    assert 'unattended_uid_ready =' not in text
    assert 'unattended_uid_ready=true' not in text
