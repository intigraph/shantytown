"""The gitleaks pre-push hook, driven by a fake gitleaks that behaves like 8.30.1.

gitleaks 8.30.1 opens --report-path itself and could not open /dev/stdout inside the
hook's command substitution: it exited 1, and the hook read every rc=1 as a credential,
so each clean push was refused once gitleaks was installed. The fake refuses
/dev/stdout the same way, so these cases fail against that hook and pass only when the
findings come from a real report file.
"""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / 'scripts' / 'pre-push-gitleaks.sh'
MARKER = 'FAKE-TEST-CREDENTIAL-'  # what the fake scanner reports as a secret

FAKE_GITLEAKS = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
report = range_ = None
for arg in sys.argv[1:]:
    if arg.startswith('--log-opts='):
        range_ = arg.split('=', 1)[1]
    if arg.startswith('--report-path='):
        report = arg.split('=', 1)[1]
args = sys.argv[1:]
if '--report-path' in args:
    report = args[args.index('--report-path') + 1]
if report in ('/dev/stdout', '/dev/fd/1', '-'):
    print('open %s: permission denied' % report, file=sys.stderr)
    sys.exit(1)
mode = os.environ.get('FAKE_GITLEAKS_MODE', 'scan')
if mode == 'error':          # crashes before writing any report
    print('fatal: scanner error', file=sys.stderr)
    sys.exit(1)
if mode == 'empty-report':   # exits 1 but its report lists nothing
    open(report, 'w').write('[]')
    sys.exit(1)
if mode == 'garbage-report':
    open(report, 'w').write('not json')
    sys.exit(1)
log = subprocess.run(['git', 'log', '-p', '--format=commit %H'] + range_.split(),
                     capture_output=True, text=True, check=True).stdout
findings, commit, path = [], '', ''
for line in log.splitlines():
    if line.startswith('commit '):
        commit = line.split()[1]
    elif line.startswith('+++ b/'):
        path = line[6:]
    elif line.startswith('+') and os.environ['FAKE_MARKER'] in line:
        findings.append(dict(RuleID='fake-rule', File=path, StartLine=1, Commit=commit,
                             Match='REDACTED', Secret='REDACTED'))
open(report, 'w').write(json.dumps(findings))
sys.exit(1 if findings else 0)
'''


@pytest.fixture
def push(tmp_path):
    fake = tmp_path / 'bin' / 'gitleaks'
    fake.parent.mkdir()
    fake.write_text(FAKE_GITLEAKS)
    fake.chmod(0o755)
    scratch = tmp_path / 'tmp'
    scratch.mkdir()
    repo = tmp_path / 'repo'
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(HOME=str(tmp_path), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
               GITLEAKS_BIN=str(fake), FAKE_MARKER=MARKER, TMPDIR=str(scratch))

    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    subprocess.run(['git', 'init', '-q', str(repo)], env=env, check=True)
    git('config', 'user.email', 't@example.invalid')
    git('config', 'user.name', 't')
    (repo / 'seed.txt').write_text('seed\n')
    git('add', '.')
    git('commit', '-qm', 'seed')

    def run(content, mode='scan'):
        base = git('rev-parse', 'HEAD')
        (repo / 'change.txt').write_text(content)
        git('add', '.')
        git('commit', '-qm', 'change')
        head = git('rev-parse', 'HEAD')
        result = subprocess.run(
            ['bash', str(HOOK), 'origin', 'git@example.com:o/r.git'], cwd=repo,
            input=f'refs/heads/x {head} refs/heads/x {base}\n', capture_output=True, text=True,
            env=dict(env, FAKE_GITLEAKS_MODE=mode), timeout=60)
        assert list(scratch.iterdir()) == [], 'the private report directory was left behind'
        return result

    return run


def test_clean_push_passes_with_a_scanner_that_refuses_dev_stdout(push):
    result = push('nothing secret here\n')
    assert result.returncode == 0, result.stderr
    assert 'REFUSED' not in result.stderr


def test_planted_credential_is_refused_with_the_finding_listed(push):
    result = push(f'token = "{MARKER}abc123"\n')
    assert result.returncode == 1
    assert 'a credential in the commits being pushed (refs/heads/x)' in result.stderr
    assert 'fake-rule  change.txt:1  commit ' in result.stderr
    assert 'could not scan' not in result.stderr
    assert 'abc123' not in result.stderr


@pytest.mark.parametrize('mode', ['error', 'empty-report', 'garbage-report'])
def test_scanner_error_is_refused_as_could_not_scan(push, mode):
    result = push('nothing secret here\n', mode=mode)
    assert result.returncode == 1
    assert 'gitleaks could not scan refs/heads/x' in result.stderr
    assert 'a credential in the commits' not in result.stderr


def test_selftest_passes_against_real_gitleaks_when_installed():
    gitleaks = shutil.which('gitleaks')
    if gitleaks is None:
        pytest.skip('gitleaks is not installed; the fake-scanner cases above still run')
    result = subprocess.run(['bash', str(HOOK), '--selftest'], capture_output=True, text=True,
                            env=dict(os.environ, GITLEAKS_BIN=gitleaks), timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.rstrip().endswith('PASS')
