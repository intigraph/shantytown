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
        super().__init__('git.example')
        self.world = Forge()
        self.bad_head = False
        self.lost = False

    def __call__(self, path, body=None):
        if body is not None:
            self.world.writes.append(deepcopy(body))
            result = {'number': 99, 'html_url': f'{self.base}/{REPO}/pulls/99',
                      'head': {'sha': BASE if self.bad_head else HEAD, 'ref': 'feature',
                               'repo': {'full_name': REPO}},
                      'base': {'sha': BASE, 'ref': 'main'}}
            self.world.rows = [dict(result, state='open')]
            if self.lost:
                raise p.Refused('lost reply')
            return result
        result = self.world(path)
        if path == f"repos/{REPO}":
            result.update(private=True, internal=False)
        return result


@pytest.mark.parametrize('lost', [False, True])
@pytest.mark.parametrize('fault', [None, 'repo', 'head', 'ref', 'base', 'base-sha'])
def test_browser_url_is_not_the_configured_api_origin(candidate, lost, fault):
    class BrowserURLForge(Forgejo):
        def __call__(self, path, body=None):
            result = super().__call__(path, body)
            if body is not None:
                self.world.rows[0]['html_url'] = f'https://browser.example:8443/{REPO}/pulls/99'
                row = self.world.rows[0]
                if fault == 'repo':
                    row['head']['repo']['full_name'] = 'other/repo'
                elif fault == 'head':
                    row['head']['sha'] = 'c' * 40
                elif fault == 'ref':
                    row['head']['ref'] = 'other'
                elif fault == 'base':
                    row['base']['ref'] = 'other'
                elif fault == 'base-sha':
                    row['base']['sha'] = 'c' * 40
                if lost:
                    raise p.Refused('lost reply')
            return result

    api = BrowserURLForge()
    if fault:
        with pytest.raises(p.Indeterminate):
            p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
    else:
        result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
        assert result['created'] == f'{api.base}/{REPO}/pulls/99'
        assert result['candidate']['head'] == HEAD
    assert len(api.world.writes) == 1


@pytest.mark.parametrize('aliased', [False, True])
def test_routes_origin_to_forgejo_before_github(monkeypatch, candidate, aliased):
    if aliased:
        monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
        monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', 'git.example')
    api = Forgejo()
    monkeypatch.setattr(p, 'git', lambda *a: f'git@git.example:{REPO}.git')
    monkeypatch.setattr(p, 'candidate', lambda *a: deepcopy(candidate))
    monkeypatch.setattr(p.ForgejoAPI, '__call__', lambda self, *a, **kw: api(*a, **kw))
    monkeypatch.setattr(p, 'github', lambda *a, **kw: pytest.fail('contacted GitHub'))
    result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True)
    assert result['created'] == f'{api.base}/{REPO}/pulls/99'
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
    monkeypatch.setenv('SHANTY_FORGE_TOKEN', 'private-token')
    assert p.ForgejoAPI('git.example')('repos/a/b/pulls?per_page=100&page=2') == []
    assert seen[0].full_url == 'http://git.example/api/v1/repos/a/b/pulls?limit=100&page=2'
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
    assert p.pages(p.ForgejoAPI('git.example'), 'repos/a/b/pulls') == rows
    assert calls == list(range(1, (len(rows) + cap - 1) // cap + 2))


def test_forgejo_inventory_refuses_repeated_pages(monkeypatch):
    calls = []
    def request(self, path):
        calls.append(path)
        return [dict(number=1)]
    monkeypatch.setattr(p.ForgejoAPI, '__call__', request)
    with pytest.raises(p.Refused, match='repeat'):
        p.pages(p.ForgejoAPI('git.example'), 'repos/a/b/pulls')
    assert len(calls) == 2


def test_forgejo_inventory_refuses_bound_without_empty_page(monkeypatch):
    calls = []
    def request(self, path):
        calls.append(path)
        return [dict(number=len(calls))]
    monkeypatch.setattr(p.ForgejoAPI, '__call__', request)
    with pytest.raises(p.Refused, match='coverage bound'):
        p.pages(p.ForgejoAPI('git.example'), 'repos/a/b/pulls', maximum=3)
    assert len(calls) == 3


def test_forgejo_override_cannot_select_other_host(monkeypatch):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://other.example')
    with pytest.raises(p.Refused, match='origin host'):
        p.ForgejoAPI('git.example')


@pytest.mark.parametrize('aliases,host', [
    ('git.example', 'git.example'), (' OTHER.EXAMPLE, GiT.ExAmPlE ', 'GIT.EXAMPLE'),
    ('', 'API.EXAMPLE'), ('  ', 'api.example'),
])
def test_forgejo_alias_keeps_requests_and_credentials_on_api(monkeypatch, aliases, host):
    from types import SimpleNamespace
    seen = []
    def open_request(request, **kw):
        seen.append(request)
        return io.BytesIO(b'[]')
    monkeypatch.setattr(p.urllib.request, 'build_opener', lambda *a: SimpleNamespace(open=open_request))
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', aliases)
    monkeypatch.setenv('SHANTY_FORGE_TOKEN', 'test-token')
    api = p.ForgejoAPI(host)
    assert api('repos/a/b/pulls') == []
    assert seen[0].full_url == 'http://api.example/api/v1/repos/a/b/pulls'
    assert seen[0].get_header('Authorization') == 'token test-token'


@pytest.mark.parametrize('host', ['other.example', 'sub.git.example', 'git.example.other'])
def test_forgejo_alias_never_matches_suffix_or_unlisted_host(monkeypatch, host):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', 'git.example')
    with pytest.raises(p.Refused, match='origin host'):
        p.ForgejoAPI(host)


@pytest.mark.parametrize('alias', [
    'git.example:3000', '*.git.example', 'git.*', 'http://git.example', 'git.example/path',
    'git.example,', ',git.example', 'git.example,,other.example', '-git.example', 'git..example',
])
def test_forgejo_invalid_alias_refused_at_parse_time(monkeypatch, alias):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', alias)
    monkeypatch.setattr(p.urllib.request, 'build_opener', lambda *a: pytest.fail('opened transport'))
    # Even a matching API host cannot hide a malformed allowlist.
    with pytest.raises(p.Refused, match='exact hostnames'):
        p.ForgejoAPI('api.example')


@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
def test_forgejo_alias_does_not_follow_api_redirect(monkeypatch, status):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('Authorization')))
            self.send_response(status)
            self.send_header('Location', '/redirect-target')
            self.end_headers()
        def log_message(self, *args):
            pass
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('SHANTY_FORGE_URL', f'http://127.0.0.1:{server.server_port}')
            monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', 'git.example')
            monkeypatch.setenv('SHANTY_FORGE_TOKEN', 'test-token')
            with pytest.raises(p.ForgejoError) as error:
                p.ForgejoAPI('git.example')('repos/a/b')
            assert error.value.status == status
            assert seen == [('/api/v1/repos/a/b', 'token test-token')]
        finally:
            server.shutdown()
            thread.join()


NEW_BUDGET, OLD_BUDGET = 'SHANTY_PREPUSH_LINT_TIMEOUT', 'AEGIS_PREPUSH_LINT_TIMEOUT'


@pytest.fixture(autouse=True)
def _no_host_hook_budget(monkeypatch):
    monkeypatch.delenv(OLD_BUDGET, raising=False)


@pytest.mark.parametrize('declared,expected,noticed', [
    ({}, 600, 0), ({NEW_BUDGET: '120'}, 600, 0), ({NEW_BUDGET: '900'}, 960, 0),
    ({OLD_BUDGET: '120'}, 600, 1), ({OLD_BUDGET: '900'}, 960, 1),
    ({NEW_BUDGET: '900', OLD_BUDGET: '1800'}, 960, 0),
    ({NEW_BUDGET: '900', OLD_BUDGET: 'unbounded'}, 960, 0),
])
def test_push_budget_covers_declared_hook(monkeypatch, caplog, declared, expected, noticed):
    for name, value in declared.items():
        monkeypatch.setenv(name, value)
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: calls.append(kw))
    eph._git('push', 'origin', 'feature')
    task_publication._git('push', 'origin', 'feature')
    eph._git('rev-parse', 'HEAD')
    assert [c['timeout'] for c in calls] == [expected, expected, 60]
    assert caplog.text.count(f'{OLD_BUDGET} is deprecated; use {NEW_BUDGET}') == noticed


@pytest.mark.parametrize('bad', ['unbounded', '', '0', '3541'])
@pytest.mark.parametrize('name,other', [(NEW_BUDGET, None), (OLD_BUDGET, None), (NEW_BUDGET, OLD_BUDGET)])
def test_invalid_hook_budget_never_pushes(monkeypatch, name, other, bad):
    monkeypatch.setenv(name, bad)
    if other:
        monkeypatch.setenv(other, '900')  # a good old value never rescues a bad new one
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('dispatched push'))
    with pytest.raises(ValueError, match=name):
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


@pytest.mark.parametrize("draft", [False, True])
def test_overlap_only_explicit_draft_adds_wip(candidate, draft):
    from test_pr_preflight import pull
    api = Forgejo()
    api.world.rows = [pull()]
    result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [],
                   create=True, draft=draft, api=api)
    assert result['draft'] is draft
    assert api.world.writes[0]['draft'] is draft
    assert api.world.writes[0]['title'] == ('WIP: Title' if draft else 'Title')


@pytest.mark.parametrize('reply', ['malformed', 'unparseable', 'valid', 'rejected'])
@pytest.mark.parametrize('remote', ['exact', 'absent', 'wrong-head', 'wrong-base', 'wrong-base-sha', 'wrong-ref', 'multiple'])
def test_forgejo_create_always_uses_remote_readback(candidate, reply, remote):
    class ReadbackForge(Forgejo):
        def __call__(self, path, body=None):
            if body is None:
                return super().__call__(path)
            result = super().__call__(path, body)
            self.world.rows[0]['base']['ref'] = 'main'
            if remote == 'absent':
                self.world.rows = []
            elif remote == 'wrong-head':
                self.world.rows[0]['head']['sha'] = 'c' * 40
            elif remote == 'wrong-base':
                self.world.rows[0]['base']['ref'] = 'other'
            elif remote == 'wrong-base-sha':
                self.world.rows[0]['base']['sha'] = 'c' * 40
            elif remote == 'wrong-ref':
                self.world.rows[0]['head']['ref'] = 'other'
            elif remote == 'multiple':
                other = deepcopy(self.world.rows[0])
                other['number'] = 100
                other['html_url'] = f'{self.base}/{REPO}/pulls/100'
                self.world.rows.append(other)
            if reply == 'unparseable':
                raise p.Refused('forge response unverified: JSONDecodeError')
            if reply == 'rejected':
                raise p.ForgejoError('POST', path, 1, 422, 'rejected')
            return None if reply == 'malformed' else result

    api = ReadbackForge()
    if remote == 'exact':
        result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
        assert result['number'] == 99
        assert result['created'] == f'{api.base}/{REPO}/pulls/99'
        assert result['candidate']['head'] == HEAD
    else:
        with pytest.raises(p.Indeterminate):
            p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
    assert len(api.world.writes) == 1


@pytest.mark.parametrize('remote_exists', [True, False])
def test_forgejo_receipt_uses_verified_readback(candidate, monkeypatch, tmp_path, capsys, remote_exists):
    from shantytown.cli import build_parser
    from shantytown import publication_receipt
    class LostBodyForge(Forgejo):
        def __call__(self, path, body=None):
            result = super().__call__(path, body)
            if body is not None:
                if not remote_exists:
                    self.world.rows = []
                return None
            return result
    api = LostBodyForge()
    run = p.run
    monkeypatch.setattr(p, 'run', lambda *a, **kw: run(*a, **kw, api=api))
    monkeypatch.setenv('SHANTY_AGENT', 'eph-test')
    receipts = []
    monkeypatch.setattr(publication_receipt, 'submit',
                        lambda root, name, receipt, checkout: receipts.append(receipt) or 'recorded')
    body = tmp_path / 'body.md'
    body.write_text('Concrete change')
    args = build_parser().parse_args(['--root', str(tmp_path), 'repo', 'pr', REPO, '--bead', 'project-new',
        '--create', '--title', 'Title', '--body-file', str(body)])
    assert p.command(args) == (0 if remote_exists else 2)
    if remote_exists:
        assert receipts == [dict(repo=REPO, head=HEAD, branch='feature', pr=99,
                                 url=f'{api.base}/{REPO}/pulls/99', verified=True,
                                 authorship=f'authorship off: no verdict_graph configured at {tmp_path}')]
    else:
        assert receipts == []
    capsys.readouterr()

@pytest.mark.parametrize('remote', ['exact', 'absent', 'wrong', 'ambiguous', 'unreadable'])
@pytest.mark.parametrize('reply', ['timeout', 'non-201'])
def test_indeterminate_create_recovers_from_pull_refs(candidate, monkeypatch, remote, reply):
    class UnavailableReadback(Forgejo):
        def __call__(self, path, body=None):
            if body is not None:
                super().__call__(path, body)
                if reply == 'timeout':
                    raise TimeoutError('response lost')
                raise p.ForgejoError('POST', path, 1, 502, 'gateway error')
            if self.world.writes:
                raise p.Refused('API read unavailable')
            return super().__call__(path)
    api = UnavailableReadback()
    calls = []
    def git(checkout, *args):
        calls.append(args)
        if remote == 'unreadable':
            raise p.Refused('remote unavailable')
        sha = BASE if remote == 'wrong' else HEAD
        rows = '' if remote == 'absent' else f'{sha}\trefs/pull/99/head\n'
        if remote == 'ambiguous':
            rows += f'{HEAD}\trefs/pull/100/head\n'
        return rows
    monkeypatch.setattr(p, 'git', git)
    if remote == 'exact':
        result = p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
        assert result['created'] == f'{api.base}/{REPO}/pulls/99'
        assert result['candidate']['head'] == HEAD
    else:
        with pytest.raises(p.Indeterminate):
            p.run('.', REPO, 'main', 'project-new', 'Body', 'Title', [], create=True, api=api)
    assert len(api.world.writes) == 1
    assert calls == [('ls-remote', 'origin', 'refs/pull/*/head')]

@pytest.mark.parametrize('already_pushed', [True, False])
def test_teardown_recognizes_remote_even_when_push_rejected(tmp_path, already_pushed):
    calls = []
    reads = 0
    branch = 'wt/eph-task-abc123'
    def git(*args):
        nonlocal reads
        operation = args[2]
        calls.append(operation)
        output = {'symbolic-ref': branch, 'rev-list': '1', 'rev-parse': HEAD,
                  'remote': 'https://forge.example/o/n.git'}
        if operation == 'ls-remote':
            reads += 1
            output[operation] = f'{HEAD}\trefs/heads/{branch}' if already_pushed or reads > 1 else ''
        return subprocess.CompletedProcess(args, 1 if operation == 'push' else 0,
                                           output.get(operation, ''), 'failed to update ref')
    rec = dict(job='task', name='eph-task-abc123', workspace=str(tmp_path))
    assert eph.push_stranded_work(rec, git=git).startswith('pushed ')
    assert rec['publication']['head'] == HEAD
    assert calls.count('push') == (0 if already_pushed else 1)


@pytest.mark.parametrize('remote', [
    'ssh://git@git.example/example/project.git',
    'http://git.example:3000/example/project.git',
    'https://api.example/example/project.git',
    'git@GIT.EXAMPLE:example/project.git',
])
def test_canonical_api_accepts_declared_origin_alias(monkeypatch, remote):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', 'git.example')
    monkeypatch.setattr(p, 'git', lambda *args: remote)
    api = p.ForgejoAPI('api.example')
    p.verify_origin('.', REPO, api)
    assert api.base == 'http://api.example'


@pytest.mark.parametrize('remote,aliases', [
    ('git@git.example:example/project.git', ''),
    ('git@other.example:example/project.git', 'git.example'),
    ('git@git.example:other/project.git', 'git.example'),
    ('git@git.example:example/other.git', 'git.example'),
    ('git@github.com:example/project.git', 'git.example'),
])
def test_canonical_api_refuses_undeclared_origin_or_wrong_repo(monkeypatch, remote, aliases):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', aliases)
    monkeypatch.setattr(p, 'git', lambda *args: remote)
    with pytest.raises(p.Refused, match='candidate origin'):
        p.verify_origin('.', REPO, p.ForgejoAPI('api.example'))


def test_forge_aliases_do_not_authorize_github_origins(monkeypatch):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://api.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', 'git.example')
    monkeypatch.setattr(p, 'git', lambda *args: 'git@github.com:example/project.git')
    p.verify_origin('.', REPO, p.github)
    monkeypatch.setattr(p, 'git', lambda *args: 'git@git.example:example/project.git')
    with pytest.raises(p.Refused, match='candidate origin'):
        p.verify_origin('.', REPO, p.github)


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("large", [False, True])
def test_overlap_handoff_without_comments_on_retry(candidate, failed, large):
    from test_pr_preflight import pull, create, OTHER

    class OverlapForge(Forgejo):
        def __call__(self, path, body=None):
            if path.startswith(f"repos/{REPO}/labels?"):
                return [{"id": 7, "name": "overlap"}] if path.endswith("&page=1") else []
            if path.endswith("/labels"):
                assert body == {"labels": [7]}
                if failed:
                    raise p.Refused("label unavailable")
                self.world.writes.append(body)
                return {}
            return super().__call__(path, body)

    api = OverlapForge()
    if large:
        candidate["files"] = [f"src/{i:04d}/{'x' * 90}.py" for i in range(700)]
    api.world.rows = [pull(files=candidate["files"])]
    api.lost = True
    result = create(api)
    assert result["overlaps"][0]["head"] == OTHER
    assert result["overlaps"][0]["files"] == candidate["files"]
    body = api.world.writes[0]["body"]
    assert len(body) <= 65_536
    assert (f"PR #1 @ {OTHER}" in body) == (not large)
    assert any("body limit" in w for w in result["warnings"]) == large
    assert any("label unavailable" in w for w in result["warnings"]) == failed
    with pytest.raises(p.Refused, match="already has an open PR"):
        create(api)
    assert api.world.writes[1:] == ([] if failed else [{"labels": [7]}])


@pytest.mark.parametrize("backend", [Forge, Forgejo])
@pytest.mark.parametrize("size", [
    65_400,  # Required trailers fit, but the disposition would reach 65,632.
    65_536 - 104 - 128 - 106,
    65_536 - 104 - 128 - 106 + 1,
    65_536 - 104 - 128,
    65_536 - 104 - 128 + 1,
    65_536 - 104,
    65_536 - 104 + 1,
])
def test_private_body_budget(candidate, backend, size):
    from test_pr_preflight import OTHER, pull

    attempts = []

    class LimitedForge(backend):
        def __call__(self, path, body=None):
            if body is not None:
                attempts.append(path)
                assert path == f"repos/{REPO}/pulls"
                length = len(body["body"])
                if length > 65_536:
                    error = p.ForgejoError if backend is Forgejo else p.GitHubError
                    raise error("POST", path, 1, 422, f"body too long ({length})")
            return super().__call__(path, body)

    api = LimitedForge()
    world = api.world if backend is Forgejo else api
    world.rows = [pull()]
    description = "x" * size
    reason = "Different behavior in the shared module; integration covered."
    decision = {"number": 1, "head": OTHER, "action": "independent", "reason": reason}
    disposition = f"\n- PR #1 @ {OTHER}: independent — {reason}"
    assert len(disposition) == 128

    def submit():
        return p.run(".", REPO, "main", "project-new", description, "Title",
                     [decision], create=True, api=api, ending_public=False)

    if size + 104 > 65_536:
        with pytest.raises(p.Refused, match="body limit") as refused:
            submit()
        assert refused.value.create_sent is False
        assert attempts == []
        return

    result = submit()
    assert result["created"] and len(attempts) == 1
    assert result["dispositions"] == [decision]
    assert result["overlaps"][0]["files"] == candidate["files"]
    paths = f"\n- Advisory: PR #1 @ {OTHER}; files: src/shared.py; item families: (none)"
    assert len(paths) == 106
    trailer = "\n\nBead: project-new\n\nOverlap preflight: " + result["inventory_digest"]
    assert len(trailer) == 104
    expected = description + trailer
    full = expected + paths + disposition
    warning = "Overlap details withheld to fit the PR body limit."
    assert (warning in result["warnings"]) == (len(full) > 65_536)
    if len(full) <= 65_536:
        expected = full
    elif len(expected + disposition) <= 65_536:
        expected += disposition
    assert world.writes[0]["body"] == expected


@pytest.mark.parametrize("backend", [Forge, Forgejo])
@pytest.mark.parametrize("public", [True, False])
@pytest.mark.parametrize("filename", [
    "docs/notes fixes #42 today.md",
    "docs/(ClOsEs: org/project#42).md",
    "docs/notes\nReSoLvEd #42.md",
    "src/shared.py",
])
def test_generated_advice(candidate, backend, public, filename):
    from test_pr_preflight import OTHER, pull

    api = backend()
    world = api.world if backend is Forgejo else api
    candidate["files"] = [filename]
    world.rows = [pull(files=[filename])]
    description = "Intentional change. Fixes #17"
    result = p.run(".", REPO, "main", "project-new", description, "Title",
                   [], create=True, api=api, ending_public=public)
    assert result["created"] and len(world.writes) == 1 and not world.comments
    assert result["overlaps"][0]["files"] == [filename]
    submitted = world.writes[0]["body"]
    assert "#42" not in submitted
    required = description
    if not public:
        required += "\n\nBead: project-new\n\nOverlap preflight: " + result["inventory_digest"]
    assert submitted.startswith(required)
    if filename == "src/shared.py":
        assert filename in submitted
        assert "Overlap dispositions absent" in submitted
    else:
        assert submitted == required + f"\n- Advisory: PR #1 @ {OTHER}"
        assert any("withheld" in w for w in result["warnings"])


@pytest.mark.parametrize("backend", [Forge, Forgejo])
@pytest.mark.parametrize("size", [20, 65_300, 65_400])
def test_generated_advice_disposition(candidate, backend, size):
    from test_pr_preflight import OTHER, pull

    api = backend()
    world = api.world if backend is Forgejo else api
    world.rows = [pull()]
    decision = {"number": 1, "head": OTHER, "action": "independent",
                "reason": "Separate change.\nFiXeD: org/project#42!"}
    description = "x" * size
    result = p.run(".", REPO, "main", "project-new", description, "Title",
                   [decision], create=True, api=api, ending_public=False)
    assert result["created"] and len(world.writes) == 1 and not world.comments
    assert result["dispositions"] == [decision]
    required = description + "\n\nBead: project-new\n\nOverlap preflight: " + result["inventory_digest"]
    heading = f"\n- Advisory: PR #1 @ {OTHER}"
    assert world.writes[0]["body"] == required + (heading if size < 65_400 else "")
    assert any("issue links" in w for w in result["warnings"])


@pytest.mark.parametrize("public", [True, False])
def test_generated_advice_warning(public):
    review = {"overlaps": [], "dispositions": [],
              "warnings": ["See change (Resolves https://example.test/org/project/issues/42)."]}
    assert p._advice_has_issue_reference(review, public)


@pytest.mark.parametrize("backend", [Forge, Forgejo])
@pytest.mark.parametrize("public", [True, False])
def test_generated_advice_withheld_still_checks_final_body(candidate, backend, public, monkeypatch):
    from shantytown import publication_text
    from test_pr_preflight import create, pull

    api = backend()
    world = api.world if backend is Forgejo else api
    candidate["files"] = ["docs/notes fixes #42 today.md"]
    world.rows = [pull(files=candidate["files"])]
    scans = []

    def veto(texts, **kwargs):
        scans.append(dict(texts)["PR body"])
        if len(scans) == 2:
            raise publication_text.Refused("final scan veto")

    monkeypatch.setattr(publication_text, "scan", veto)
    with pytest.raises(p.Refused, match="final scan veto") as refused:
        create(api, ending_public=public)
    assert "#42" not in scans[-1]
    assert refused.value.create_sent is False and not world.writes and not world.comments
