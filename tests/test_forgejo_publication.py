"""Forgejo routing retains the PR creation identity and write-hazard checks."""
from copy import deepcopy
import io
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest

from shantytown import ephemeral as eph, pr_preflight as p, task_publication
from test_pr_preflight import Forge, REPO, HEAD, BASE, candidate  # noqa: F401


class Forgejo(p.ForgejoAPI):
    def __init__(self):
        super().__init__('git.lan')
        self.world = Forge()
        self.bad_head = False
        self.lost = False

    def __call__(self, path, body=None):
        if body is not None:
            self.world.writes.append(deepcopy(body))
            result = {'number': 99, 'html_url': f'{self.base}/{REPO}/pulls/99',
                      'head': {'sha': BASE if self.bad_head else HEAD, 'ref': 'feature',
                               'repo': {'full_name': REPO}},
                      'base': {'sha': BASE}}
            self.world.rows = [dict(result, state='open')]
            if self.lost:
                raise p.Refused('lost reply')
            return result
        return self.world(path)


def test_routes_origin_to_forgejo_before_github(monkeypatch, candidate):
    api = Forgejo()
    monkeypatch.setattr(p, 'git', lambda *a: f'git@git.lan:{REPO}.git')
    monkeypatch.setattr(p, 'candidate', lambda *a: deepcopy(candidate))
    monkeypatch.setattr(p.ForgejoAPI, '__call__', lambda self, *a, **kw: api(*a, **kw))
    monkeypatch.setattr(p, 'github', lambda *a, **kw: pytest.fail('contacted GitHub'))
    result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True)
    assert result['created'] == f'http://git.lan/{REPO}/pulls/99'
    assert result['candidate']['head'] == HEAD


@pytest.mark.parametrize('case', ['ok', 'wrong-head', 'lost-reply', 'duplicate'])
def test_forgejo_creation_controls(candidate, case):
    api = Forgejo()
    api.bad_head = case == 'wrong-head'
    api.lost = case == 'lost-reply'
    if case == 'duplicate':
        api.world.rows = [{'number': 1, 'head': {'ref': 'feature', 'repo': {'full_name': REPO}}}]
    if case in ('wrong-head', 'duplicate'):
        with pytest.raises(p.Refused):
            p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
        assert len(api.world.writes) == (case == 'wrong-head')
    else:
        result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
        assert result['created'].endswith('/pulls/99')
        assert len(api.world.writes) == 1


def test_forgejo_transport_translates_pagination(monkeypatch):
    seen = []
    def open_request(request, **kw):
        seen.append(request)
        return io.BytesIO(b'[]')
    from types import SimpleNamespace
    monkeypatch.setattr(p.urllib.request, 'build_opener', lambda *a: SimpleNamespace(open=open_request))
    monkeypatch.setenv('SHANTY_FORGEJO_TOKEN', 'private-token')
    assert p.ForgejoAPI('git.lan')('repos/a/b/pulls?per_page=100&page=2') == []
    assert seen[0].full_url == 'http://git.lan/api/v1/repos/a/b/pulls?limit=100&page=2'
    assert seen[0].get_header('Authorization') == 'token private-token'


@pytest.mark.parametrize('cap', [1, 50])
def test_forgejo_inventory_reads_server_capped_pages(monkeypatch, cap):
    rows = [dict(number=n) for n in range(120)]
    calls = []
    def request(self, path):
        page = int(parse_qs(urlsplit(path).query)['page'][0])
        calls.append(page)
        return rows[(page - 1) * cap:page * cap]
    monkeypatch.setattr(p.ForgejoAPI, '__call__', request)
    assert p.pages(p.ForgejoAPI('git.lan'), 'repos/a/b/pulls') == rows
    assert calls == list(range(1, (len(rows) + cap - 1) // cap + 2))


def test_forgejo_inventory_refuses_repeated_pages(monkeypatch):
    calls = []
    def request(self, path):
        calls.append(path)
        return [dict(number=1)]
    monkeypatch.setattr(p.ForgejoAPI, '__call__', request)
    with pytest.raises(p.Refused, match='repeat'):
        p.pages(p.ForgejoAPI('git.lan'), 'repos/a/b/pulls')
    assert len(calls) == 2


def test_forgejo_inventory_refuses_bound_without_empty_page(monkeypatch):
    calls = []
    def request(self, path):
        calls.append(path)
        return [dict(number=len(calls))]
    monkeypatch.setattr(p.ForgejoAPI, '__call__', request)
    with pytest.raises(p.Refused, match='coverage bound'):
        p.pages(p.ForgejoAPI('git.lan'), 'repos/a/b/pulls', maximum=3)
    assert len(calls) == 3


def test_forgejo_override_cannot_select_other_host(monkeypatch):
    monkeypatch.setenv('SHANTY_FORGEJO_URL', 'http://other.lan')
    with pytest.raises(p.Refused, match='origin host'):
        p.ForgejoAPI('git.lan')


@pytest.mark.parametrize('declared,expected', [('120', 600), ('900', 960)])
def test_push_budget_covers_declared_hook(monkeypatch, declared, expected):
    monkeypatch.setenv('AEGIS_PREPUSH_LINT_TIMEOUT', declared)
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: calls.append(kw))
    eph._git('push', 'origin', 'feature')
    task_publication._git('push', 'origin', 'feature')
    eph._git('rev-parse', 'HEAD')
    assert [c['timeout'] for c in calls] == [expected, expected, 60]


def test_invalid_hook_budget_never_pushes(monkeypatch):
    monkeypatch.setenv('AEGIS_PREPUSH_LINT_TIMEOUT', 'unbounded')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('dispatched push'))
    with pytest.raises(ValueError):
        eph._git('push', 'origin', 'feature')


def test_recovery_does_not_claim_mismatched_remote(tmp_path):
    def git(*args):
        operation = args[2]
        output = {'symbolic-ref': 'wt/eph-task-abc123', 'rev-list': '1',
                  'rev-parse': HEAD, 'remote': 'https://forge.example/o/n.git', 'ls-remote': BASE + '\trefs/heads/wt/eph-task-abc123'}
        return subprocess.CompletedProcess(args, 0, output.get(operation, ''), '')
    rec = dict(job='task', name='eph-task-abc123', workspace=str(tmp_path))
    assert 'UNKNOWN' in eph.push_stranded_work(rec, git=git)
    assert 'publication' not in rec


def test_publication_record_retains_verified_sha_and_refuses_other_tree(tmp_path):
    rec = dict(name='eph-task-abc123', job='task', state=eph.LIVE, workspace=str(tmp_path))
    eph.write(tmp_path, rec)
    receipt = dict(head=HEAD, branch='wt/eph-task-abc123', verified=True)
    eph.record_publication(tmp_path, rec['name'], receipt, tmp_path)
    assert eph.read(tmp_path, rec['name'])['publication'] == receipt
    with pytest.raises(eph.Refused):
        eph.record_publication(tmp_path, rec['name'], dict(receipt, head=BASE), tmp_path / 'other')
    assert eph.read(tmp_path, rec['name'])['publication']['head'] == HEAD


@pytest.mark.parametrize('override', [dict(job='merge'), dict(job='triage'),
                                    dict(job='triage', repo='o/n', pr=7, uid_binding={'uid': 1}),
                                    dict(state=eph.DONE)])
def test_publication_receipt_refuses_unauthorized_jobs(tmp_path, override):
    rec = dict(name='eph-task-abc123', job='task', state=eph.LIVE, workspace=str(tmp_path))
    rec.update(override)
    eph.write(tmp_path, rec)
    with pytest.raises(eph.Refused):
        eph.record_publication(tmp_path, rec['name'], dict(head=HEAD, verified=True), tmp_path)
    assert 'publication' not in eph.read(tmp_path, rec['name'])
