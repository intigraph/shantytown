from pathlib import Path
from types import SimpleNamespace
import json
import subprocess

import pytest

from shantytown import hygiene
from shantytown.answer import Answer
from shantytown.config import ConfigError, load


def run(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / 'repo'
    path.mkdir()
    run(path, 'init', '-b', 'main')
    run(path, 'config', 'user.name', 'Test')
    run(path, 'config', 'user.email', 'test@example.invalid')
    (path / 'file').write_text('one')
    run(path, 'add', '.')
    run(path, 'commit', '-m', 'initial')
    return path


def kinds(result):
    return {row['kind'] for row in result['findings']}


def policy(**kwargs):
    return hygiene.Policy(forgejo_hosts=('forge.example',), **kwargs)


def remote(repo):
    run(repo, 'remote', 'add', 'origin', 'ssh://git@forge.example/team/repo')
    run(repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')


def test_clean_and_each_missing_remote_finding(repo):
    result = hygiene.sweep([repo], policy())
    assert result['exit_code'] == 2
    assert kinds(result) == {'no_remote', 'unpushed'}
    row = next(r for r in result['findings'] if r['kind'] == 'unpushed')
    assert row['count'] == 1
    assert row['as_of_last_fetch'] == 'UNKNOWN (FETCH_HEAD missing)'
    remote(repo)
    assert hygiene.sweep([repo], policy())['exit_code'] == 0
    run(repo, 'remote', 'set-url', 'origin', 'git@github.com:team/repo.git')
    assert kinds(hygiene.sweep([repo], policy())) == {'no_forgejo_remote'}


def test_dirty_files_and_exemptions(repo):
    remote(repo)
    (repo / 'file').write_text('changed')
    (repo / 'new\nfile').write_text('new')
    result = hygiene.sweep([repo], policy())
    assert kinds(result) == {'modified', 'untracked'}
    assert len(result['findings']) == 2
    result = hygiene.sweep([repo], policy(exemptions=(str(repo / '*'),)))
    assert result['exit_code'] == 0


def test_unpushed_other_branch_and_last_fetch(repo):
    remote(repo)
    fetch = repo / '.git' / 'FETCH_HEAD'
    fetch.touch()
    run(repo, 'checkout', '-b', 'other')
    (repo / 'file').write_text('two')
    run(repo, 'commit', '-am', 'second')
    run(repo, 'checkout', 'main')
    result = hygiene.sweep([repo], policy())
    assert kinds(result) == {'unpushed'}
    assert result['findings'][0]['count'] == 1
    assert result['findings'][0]['as_of_last_fetch'].endswith('+00:00')
    run(repo, 'update-ref', 'refs/remotes/origin/other', 'other')
    assert hygiene.sweep([repo], policy())['exit_code'] == 0


def test_nonrepo_root_discovery_and_dedup(repo, tmp_path):
    remote(repo)
    (tmp_path / 'loose').write_text('work')
    result = hygiene.sweep([tmp_path, repo, repo / 'file'], policy())
    assert result['repositories'] == 1
    assert result['findings'] == [{'path': str(tmp_path / 'loose'), 'kind': 'no_git'}]
    assert result['exit_code'] == 2


def test_missing_and_broken_git_are_unknown(repo, tmp_path):
    assert hygiene.sweep([tmp_path / 'missing'], policy())['exit_code'] == 3
    (repo / '.git' / 'HEAD').write_text('corrupt')
    result = hygiene.sweep([repo], policy())
    assert result['exit_code'] == 3
    assert kinds(result) == {'unknown'}


def test_limit_is_unknown(tmp_path):
    (tmp_path / 'file').touch()
    assert hygiene.sweep([tmp_path], policy(), max_entries=1)['exit_code'] == 3


def test_unborn_branch(tmp_path):
    run(tmp_path, 'init')
    assert kinds(hygiene.sweep([tmp_path], policy())) == {'no_remote'}


def test_worktree_gitfile(repo, tmp_path):
    remote(repo)
    tree = tmp_path / 'tree'
    run(repo, 'worktree', 'add', '--detach', str(tree))
    assert hygiene.sweep([tree], policy())['exit_code'] == 0


def test_unknown_forge_configuration(repo):
    remote(repo)
    result = hygiene.sweep([repo], hygiene.Policy())
    assert result['exit_code'] == 3
    assert kinds(result) == {'unknown'}


@pytest.mark.parametrize('url,host', [
    ('https://user:password@forge.example/team/repo', 'forge.example'),
    ('git@forge.example:team/repo.git', 'forge.example'),
    ('ssh://git@forge.example:2222/team/repo', 'forge.example'),
    ('/local/repo', None),
])
def test_remote_url_host(url, host):
    assert hygiene.remote_host(url) == host


def test_config_and_command_roots(tmp_path, repo, capsys):
    remote(repo)
    root = tmp_path / '.shanty'
    root.mkdir()
    (root / 'shantytown.toml').write_text(
        '[hygiene]\nroots = ["' + str(repo) + '"]\n'
        'forgejo_hosts = ["forge.example"]\nexemptions = []\n')
    assert load(root).hygiene.roots == (str(repo),)
    registry = SimpleNamespace(all=lambda: Answer.complete_read(
        [SimpleNamespace(workspace=str(tmp_path / 'absent'))], how='test'))
    args = SimpleNamespace(root=root, paths=[], roots=True, json=True)
    assert hygiene.command(args, registry) == 3
    assert json.loads(capsys.readouterr().out)['findings'][0]['kind'] == 'unknown'
    args.paths = [repo]
    assert hygiene.command(args) == 0


@pytest.mark.parametrize('table', ['roots = "oops"', 'exemptions = [1]',
                                    'forgejo_hosts = ["https://forge.example"]', 'typo = []'])
def test_bad_configuration(tmp_path, table):
    (tmp_path / 'shantytown.toml').write_text('[hygiene]\n' + table)
    with pytest.raises(ConfigError):
        load(tmp_path)


def test_git_failure_and_timeout_remain_unknown(repo, monkeypatch):
    def unavailable(*args, **kwargs):
        raise subprocess.TimeoutExpired('git', 15)
    monkeypatch.setattr(hygiene.subprocess, 'run', unavailable)
    assert hygiene.sweep([repo], policy())['exit_code'] == 3


def test_parser_alias():
    from shantytown.cli import _parse_args
    assert _parse_args(['hygiene', '/tmp']).cmd == 'hygiene'
    assert _parse_args(['ops', 'hygiene', '--roots']).cmd == 'hygiene'


def test_metrics_replace_findings_and_report_unknown(repo, tmp_path):
    output = tmp_path / 'collector' / 'hygiene.prom'
    args = SimpleNamespace(root=tmp_path, paths=[repo], metrics=output, json=False)
    assert hygiene.command(args) == 2
    assert 'kind="no_remote"} 1' in output.read_text()
    remote(repo)
    assert hygiene.command(args) == 3
    assert 'kind="unknown"} 1' in output.read_text()
    (tmp_path / 'shantytown.toml').write_text('[hygiene]\nforgejo_hosts=["forge.example"]')
    assert hygiene.command(args) == 0
    assert output.read_text().count('} 0\n') == 7
    args.metrics = output.parent
    assert hygiene.command(args) == 3
