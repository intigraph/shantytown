"""Which patterns file the push guard and its installer use.

Every case runs the real scripts in a disposable home with fixture names only.
The first file that exists decides. A file at the new path that is unusable
refuses; it never hands the decision to an older file.
"""
import os
from pathlib import Path
import subprocess

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
GUARD, INSTALLER = SCRIPTS / 'pre-push-scrub-guard.sh', SCRIPTS / 'install-scrub-guard.sh'
ZERO = '0' * 40
NEW, OLD = '.config/shantytown/scrub-patterns.conf', '.config/aegis/scrub-patterns.conf'
NOTICE = 'reading the former default'


def conf(name):
    return f'internal_host_re=forge\\.invalid\npatterns={name}\\.invalid\\b\n'


class Host:
    def __init__(self, tmp_path):
        self.home = tmp_path / 'home'
        self.repo = self.home / 'repo'
        self.repo.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('GIT_', 'SCRUB_'))}
        self.env.update(HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
                        SCRUB_GUARD_SOURCE_DIR=str(self.home / 'guard'),
                        SCRUB_GUARD_STATE_DIR=str(self.home / 'state'),
                        SCRUB_GUARD_TEXTFILE=str(self.home / 'scrub.prom'))
        self.git('init', '-q')
        self.git('config', 'user.name', 'fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('remote', 'add', 'origin', 'https://example.org/public.git')

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def put(self, where, text):
        path = self.home / where
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def push(self, text, url='https://example.org/public.git'):
        (self.repo / 'note.txt').write_text(text + '\n')
        self.git('add', 'note.txt')
        self.git('commit', '-qm', 'note', '--allow-empty')
        line = f'refs/heads/topic {self.git("rev-parse", "HEAD")} refs/heads/topic {ZERO}\n'
        run = subprocess.run(['bash', str(GUARD), 'origin', url], cwd=self.repo, env=self.env,
                             input=line, capture_output=True, text=True, timeout=60)
        return run.returncode, run.stderr + run.stdout

    def install(self, *args):
        run = subprocess.run(['bash', str(INSTALLER), '--root', str(self.home), *args],
                             env=self.env, capture_output=True, text=True, timeout=60)
        return run.returncode, run.stdout + run.stderr

    def scans_for(self, name, others=()):
        """The guard refuses `name` and lets each of `others` pass."""
        assert self.push(f'reach {name}.invalid')[0] == 1
        for other in others:
            self.git('reset', '-q', '--hard', 'HEAD~1')
            assert self.push(f'reach {other}.invalid')[0] == 0


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_new_path_alone(host):
    host.put(NEW, conf('newname'))
    host.scans_for('newname')
    assert NOTICE not in host.push('clean')[1]
    assert host.install()[0] == 0


def test_old_path_alone_works_as_before_with_one_notice(host):
    host.put(OLD, conf('oldname'))
    code, out = host.push('reach oldname.invalid')
    assert code == 1
    assert out.count(NOTICE) == 1 and 'SCRUB_PATTERNS_FILE' in out
    code, out = host.install()
    assert code == 0 and out.count(NOTICE) == 1


def test_new_path_wins_over_old(host):
    host.put(OLD, conf('oldname'))
    host.put(NEW, conf('newname'))
    host.push('base')
    host.scans_for('newname', others=['oldname'])
    assert NOTICE not in host.push('clean')[1]


def test_setting_wins_over_both(host):
    host.put(OLD, conf('oldname'))
    host.put(NEW, 'broken and never read\n')
    host.env['SCRUB_PATTERNS_FILE'] = str(host.put('own.conf', conf('ownname')))
    host.push('base')
    host.scans_for('ownname', others=['oldname'])
    assert host.install()[0] == 0


@pytest.mark.parametrize('setting', [None, '', 'absent'])
def test_no_file_stays_loud_and_open(host, setting):
    """Unchanged on purpose: refusing here is a separate decision."""
    if setting is not None:
        host.env['SCRUB_PATTERNS_FILE'] = str(host.home / setting) if setting else ''
    code, out = host.push('reach anything.invalid')
    assert code == 0 and 'NOT CONFIGURED' in out
    code, out = host.install()
    assert code == 1 and 'Nothing armed' in out


def test_a_named_file_that_is_missing_does_not_use_the_defaults(host):
    host.put(NEW, conf('newname'))
    host.put(OLD, conf('oldname'))
    host.env['SCRUB_PATTERNS_FILE'] = str(host.home / 'absent')
    code, out = host.push('reach newname.invalid')
    assert code == 0 and 'NOT CONFIGURED' in out and 'absent' in out


@pytest.mark.parametrize('content', [None, '', 'internal_host_re=forge\\.invalid\n'],
                         ids=['unreadable', 'empty', 'no-patterns'])
@pytest.mark.parametrize('source', ['setting', 'old'])
def test_an_unusable_file_from_an_earlier_source_stays_loud_as_before(host, source, content):
    """Only the new path refuses. These two exist on hosts today and must not
    change; neither may borrow the patterns of another file."""
    if content is None and os.geteuid() == 0:
        pytest.skip('permissions do not stop root')
    if source == 'setting':
        host.put(NEW, conf('newname'))
        host.put(OLD, conf('oldname'))
        path = host.put('own.conf', conf('ownname') if content is None else content)
        host.env['SCRUB_PATTERNS_FILE'] = str(path)
    else:
        path = host.put(OLD, conf('oldname') if content is None else content)
    if content is None:
        path.chmod(0)
    code, out = host.push('reach newname.invalid oldname.invalid')
    assert code == 0 and 'NOT CONFIGURED' in out and str(path) in out


def test_symlink_from_new_to_old_scans_without_a_notice(host):
    old = host.put(OLD, conf('oldname'))
    (host.home / NEW).parent.mkdir(parents=True)
    (host.home / NEW).symlink_to(old)
    host.scans_for('oldname')
    assert NOTICE not in host.push('clean')[1]
    code, out = host.install()
    assert code == 0 and NOTICE not in out


def test_symlink_from_old_to_new_scans_without_a_notice(host):
    new = host.put(NEW, conf('newname'))
    (host.home / OLD).parent.mkdir(parents=True)
    (host.home / OLD).symlink_to(new)
    host.scans_for('newname')
    assert NOTICE not in host.push('clean')[1]


def _dangling(path):
    path.symlink_to(path.with_name('gone'))


def _loop(path):
    path.symlink_to(path)


def _unreadable(path):
    path.write_text(conf('newname'))
    path.chmod(0)


def _closed_folder(path):
    path.write_text(conf('newname'))
    path.parent.chmod(0)


BROKEN = {
    'dangling': _dangling, 'loop': _loop, 'directory': Path.mkdir,
    'unreadable': _unreadable, 'closed-folder': _closed_folder,
    'empty': lambda p: p.write_text(''),
    'no-patterns': lambda p: p.write_text('internal_host_re=forge\\.invalid\n'),
    'empty-patterns': lambda p: p.write_text('patterns=\n'),
    'last-line-cut-off': lambda p: p.write_text('patterns=newname'),
}


@pytest.mark.parametrize('old', [True, False], ids=['old-present', 'old-absent'])
@pytest.mark.parametrize('kind', BROKEN)
def test_an_unusable_new_file_refuses_and_never_falls_through(host, kind, old):
    if kind in ('unreadable', 'closed-folder') and os.geteuid() == 0:
        pytest.skip('permissions do not stop root')
    if old:
        host.put(OLD, conf('oldname'))
    path = host.home / NEW
    path.parent.mkdir(parents=True, exist_ok=True)
    BROKEN[kind](path)
    try:
        code, out = host.push('clean')
        assert code == 1 and 'REFUSED' in out and str(path) in out
        assert NOTICE not in out and 'NOT CONFIGURED' not in out
        for args in ((), ('--check',)):
            code, out = host.install(*args)
            assert code == 1 and str(path) in out and 'Nothing armed' in out
        assert not (host.repo / '.git/hooks/pre-push').exists()
        selftest = subprocess.run(['bash', str(GUARD), '--selftest'], cwd=host.home, env=host.env,
                                  capture_output=True, text=True, timeout=300) if kind == 'dangling' else None
        if selftest:
            assert selftest.returncode == 1 and 'FAIL live config' in selftest.stdout
    finally:
        path.parent.chmod(0o755)


def test_an_unusable_new_file_still_runs_the_chained_hooks(host):
    host.put(NEW, '')
    chained = host.repo / '.git/hooks/pre-push.d/10-probe'
    chained.parent.mkdir(parents=True, exist_ok=True)
    chained.write_text('#!/bin/sh\necho CHAIN-RAN\n')
    chained.chmod(0o755)
    code, out = host.push('clean')
    assert code == 1 and 'CHAIN-RAN' in out


def test_an_invalid_expression_in_the_new_file_enforces_more_not_the_old_file(host):
    """The guard's own repair for a broken expression still applies, loudly."""
    host.put(OLD, conf('oldname'))
    host.put(NEW, 'internal_host_re=forge\\.invalid\npatterns=([\n')
    code, out = host.push('addr 10.255.' + '255.1')
    assert code == 1 and 'not a valid POSIX ERE' in out and NOTICE not in out


def test_internal_forge_stays_permissive_from_the_new_file(host):
    host.put(NEW, conf('newname'))
    assert host.push('reach newname.invalid', url='ssh://git@forge.invalid/x.git')[0] == 0
