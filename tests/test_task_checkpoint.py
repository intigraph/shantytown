"""Recovery checkpoints preserve source and keep failed publication falsifiable."""
from forge_fixtures import GITHUB, FORGEJO
import subprocess

import pytest

from shantytown import config, ephemeral as eph, task_checkpoint as checkpoint
from shantytown import job_validation
from shantytown.tooling import BEGIN, END


def git(ws, *args):
    return subprocess.run(['git', '-C', str(ws), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source(tmp_path):
    ws = tmp_path / 'source'
    ws.mkdir()
    git(ws, 'init', '-q', '-b', 'main')
    git(ws, 'config', 'user.email', 'test@example.org')
    git(ws, 'config', 'user.name', 'Test')
    (ws / 'module.py').write_text('original\n')
    (ws / 'AGENTS.md').write_text('# Instructions\n')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'initial')
    base = git(ws, 'rev-parse', 'HEAD')
    name = 'eph-task-abc123'
    git(ws, 'checkout', '-qb', f'wt/{name}')
    rec = dict(name=name, job='task', state=eph.LIVE, item='project-sample', repo='owner/repo',
               forge='github', workspace=str(ws), spawned_at=1, worktree_base_sha=base)
    root = tmp_path / 'state'
    eph.write(root, rec)
    return root, ws, rec


def test_snapshot_commits_source_and_excludes_projected_kit(source):
    _, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    (ws / 'new.py').write_text('new\n')
    (ws / '.codex').mkdir()
    (ws / '.codex/hooks.json').write_text('{}')
    (ws / 'AGENTS.md').write_text(f'# Instructions\n\n{BEGIN}\nprojected\n{END}\n')
    head = checkpoint.snapshot(rec)
    assert head != rec['worktree_base_sha']
    assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'
    assert git(ws, 'show', 'HEAD:new.py') == 'new'
    assert git(ws, 'show', 'HEAD:AGENTS.md') == '# Instructions'
    assert '.codex/hooks.json' not in git(ws, 'ls-tree', '-r', '--name-only', 'HEAD')


def test_snapshot_refuses_staged_kit_without_commit(source):
    _, ws, rec = source
    (ws / '.codex').mkdir()
    (ws / '.codex/hooks.json').write_text('{}')
    git(ws, 'add', '.codex')
    with pytest.raises(eph.Refused, match='staged launcher'):
        checkpoint.snapshot(rec)
    assert git(ws, 'rev-parse', 'HEAD') == rec['worktree_base_sha']


@pytest.mark.parametrize('cause', ['timeout', 'idle timeout', 'turn-bound', 'hold-refusal', 'blocked', 'done', 'died', 'launch stalled',
                                   'approval prompt unanswered'])
def test_every_finish_path_checkpoints_before_teardown(source, monkeypatch, cause):
    root, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    calls = []

    def publish(record, head, **kwargs):
        assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'
        calls.append('publish')
        return dict(repo=record['repo'], pr=7, branch=f"wt/{record['name']}", head=head, verified=True)

    monkeypatch.setattr(checkpoint, 'publish', publish)
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    monkeypatch.setattr(eph, 'notify', lambda *a, **k: [])
    def teardown(name):
        saved = eph.read(root, name)
        assert saved['end_publication']['state'] == 'published'
        assert saved['publication']['head'] == git(ws, 'rev-parse', 'HEAD')
        calls.append('teardown')
    eph.finish(root, rec['name'], 'done' if cause == 'done' else 'blocked', '', cause,
               persist_event=lambda *a: None, comment=lambda *a: None,
               schedule_teardown=teardown, now=2)
    assert calls == ['publish', 'teardown']


def test_publication_refusal_is_retained_without_retry(source, monkeypatch):
    root, _, rec = source
    rec['publication_refusal'] = 'policy hold'
    monkeypatch.setattr(checkpoint, 'publish', lambda *a, **k: pytest.fail('bypassed refusal'))
    assert 'unpublished' in checkpoint.preserve(root, rec, api=None)
    assert 'policy hold' in eph.read(root, rec['name'])['end_publication']['reason']
    assert checkpoint.preserve(root, rec, api=None) == ''


def test_lost_publication_reply_is_recorded_once(source, monkeypatch):
    root, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    calls = []
    def lost(*a, **k):
        calls.append(1)
        raise TimeoutError('acknowledgement unknown')
    monkeypatch.setattr(checkpoint, 'publish', lost)
    assert 'unpublished' in checkpoint.preserve(root, rec, api=None)
    assert checkpoint.preserve(root, rec, api=None) == ''
    assert calls == [1]
    assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'


def test_respawn_resumes_only_same_item_repository_and_forge(source):
    root, _, rec = source
    rec.update(result={'verdict': 'blocked'}, publication={'pr': 7, 'verified': True})
    eph.write(root, rec)
    new = {**rec, 'name': 'eph-task-def456', 'publication': None, 'result': None}
    checkpoint.resume(root, new)
    assert new['pr'] == 7 and new['resumed_from'] == rec['name']
    other = {**new, 'repo': 'other/repo'}
    other.pop('pr')
    checkpoint.resume(root, other)
    assert 'pr' not in other


@pytest.mark.parametrize('status', [0, 7])
def test_focused_validation_publishes_only_on_success(monkeypatch, status):
    calls = []
    def validate(workspace, command, **kwargs):
        assert command == ['pytest', '-q']
        assert kwargs['prepare'] == 'export CHECK_READY=yes'
        calls.append('validate')
        return status
    monkeypatch.setattr(job_validation, 'validate', validate)
    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout='a' * 40 + '\n')
    monkeypatch.setattr(job_validation.subprocess, 'run', run)
    assert job_validation.main(['--focused', '--prepare', 'export CHECK_READY=yes',
                                '--', 'pytest', '-q']) == status
    assert calls[0] == 'validate'
    assert len(calls) == (3 if status == 0 else 1)
    if status == 0:
        assert calls[-1] == ['st', 'agent', 'spawn', '--publish', '--head', 'a' * 40]


def test_publish_first_configuration_defaults_on_and_rejects_non_bool(tmp_path):
    assert config._ephemeral(tmp_path, {}).task_publish_first is True
    assert config._ephemeral(tmp_path, {'task_publish_first': False}).task_publish_first is False
    with pytest.raises(config.ConfigError, match='must be true or false'):
        config._ephemeral(tmp_path, {'task_publish_first': 'yes'})


def test_unfinished_checkpoint_pushes_the_branch_and_opens_no_pr(source, monkeypatch):
    """aegis-b3d9: no draft PR for unfinished work; the pushed branch is the checkpoint."""
    _, ws, rec = source
    head = git(ws, 'rev-parse', 'HEAD')
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('opened a PR'))
    pushed = []

    def push(record, at, **kwargs):
        pushed.append(at)
        return {'repo': record['repo'], 'branch': f"wt/{record['name']}", 'head': at,
                'verified': True, 'pr': None, 'branch_only': True}
    monkeypatch.setattr(checkpoint, 'push_branch', push)
    for verdict in (None, 'blocked', 'failed'):
        receipt = checkpoint.publish(rec, head, api=lambda *a, **k: pytest.fail('PR API'), verdict=verdict)
        assert receipt['pr'] is None and receipt['branch_only'] and receipt['head'] == head
    assert pushed == [head] * 3


def test_branch_checkpoint_refuses_a_moved_head_before_any_push(source, monkeypatch):
    _, ws, rec = source
    monkeypatch.setattr(eph, 'push_stranded_work', lambda *a, **k: pytest.fail('pushed'))
    with pytest.raises(eph.Refused, match='differs from tested commit'):
        checkpoint.push_branch(rec, 'b' * 40, api=lambda *a, **k: pytest.fail('forge'))


def test_unchanged_task_does_not_open_empty_pr(source, monkeypatch):
    root, _, rec = source
    monkeypatch.setattr(checkpoint, 'publish', lambda *a, **k: pytest.fail('empty draft'))
    assert checkpoint.preserve(root, rec, api=None) == 'end publication: no-work'
    assert eph.read(root, rec['name'])['end_publication']['state'] == 'no-work'


@pytest.mark.parametrize('delivery', ['env', 'file'])
@pytest.mark.parametrize('available', [True, False])
def test_timeout_publication_receives_declared_job_credentials(source, monkeypatch, delivery, available):
    import json
    import os
    from pathlib import Path
    from shantytown import pr_preflight

    root, ws, rec = source
    root.joinpath('shantytown.toml').write_text(
        '[env]\nSHANTY_FORGE_URL="https://forge.example"\n'
        '[[credentials]]\n'
        f'name="SHANTY_FORGE_TOKEN{"_FILE" if delivery == "file" else ""}"\n'
        f'source="env:EXAMPLE_JOB_TOKEN"\ndeliver="{delivery}"\nto=["jobs"]\n'
        '[[credentials]]\nname="CREW_ONLY"\nsource="env:MISSING_CREW_SOURCE"\n'
        'deliver="env"\nto=["crew"]\n')
    if available:
        monkeypatch.setenv('EXAMPLE_JOB_TOKEN', 'synthetic-job-token')
    rec['forge'] = 'forgejo'
    eph.write(root, rec)
    (ws / 'module.py').write_text('unfinished\n')
    requests = []
    files = []

    def open_request(request, **kwargs):
        from io import BytesIO
        assert request.get_header('Authorization') == 'token synthetic-job-token'
        assert request.full_url == 'https://forge.example/api/v1/repos/owner/repo'
        requests.append(request)
        return BytesIO(json.dumps({'id': 1}).encode())

    monkeypatch.setattr(pr_preflight.urllib.request, 'build_opener',
                        lambda *a: type('Opener', (), {'open': staticmethod(open_request)})())
    def publish(record, head, *, api, **kwargs):
        assert isinstance(api, pr_preflight.ForgejoAPI)
        assert api('repos/owner/repo') == {'id': 1}
        return dict(repo=record['repo'], pr=7, branch=f"wt/{record['name']}", head=head, verified=True)

    # Observe file delivery at the real token reader, while the request is live.
    from shantytown import forgejo_auth
    read_token = forgejo_auth.token
    def token(env):
        assert 'CREW_ONLY' not in env
        if delivery == 'file':
            path = Path(env['SHANTY_FORGE_TOKEN_FILE'])
            assert path.stat().st_mode & 0o777 == 0o600
            files.append(path)
        return read_token(env)
    monkeypatch.setattr(forgejo_auth, 'token', token)
    monkeypatch.setattr(checkpoint, 'publish', publish)
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    monkeypatch.setattr(eph, 'notify', lambda *a, **k: [])
    before = dict(os.environ)
    eph.finish(root, rec['name'], 'blocked', '', 'timeout',
               persist_event=lambda *a: None, comment=lambda *a: None,
               schedule_teardown=lambda *a: None, now=2)
    saved = eph.read(root, rec['name'])
    assert saved['end_publication']['state'] == ('published' if available else 'unpublished')
    assert len(requests) == int(available)
    assert all(not path.exists() for path in files)
    assert dict(os.environ) == before
    assert 'synthetic-job-token' not in json.dumps(saved)


@pytest.mark.parametrize('item', [None, '', 'invalid', 'project-one two', 42,
                                  'project-', 'project--one', 'project-one-', '-project-one',
                                  'project-one-.2', 'project-one-two.', 'project-one-two\n',
                                  'project-one/two-three'])
def test_checkpoint_rejects_invalid_item_before_io(source, monkeypatch, item):
    _, ws, rec = source
    head = git(ws, 'rev-parse', 'HEAD')
    rec['item'] = item
    monkeypatch.setattr(checkpoint.preflight, 'git', lambda *a: pytest.fail('Git before item validation'))
    with pytest.raises(eph.Refused, match='concrete work-item ID'):
        checkpoint.publish(rec, head, api=lambda *a: pytest.fail('forge before validation'))


SUMMARY = 'Finished the module change; focused tests pass.'


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
@pytest.mark.parametrize('ending', [False, True])
@pytest.mark.parametrize('item', ['project-new', 'project-new.2', 'project-docs-page-2sv'])
@pytest.mark.parametrize('fault', [None, 'existing', 'auth', 'forbidden', 'rate', 'transport', 'malformed', 'base', 'origin', 'repo', 'changed', 'lost'])
def test_checkpoint_real_preflight_preserves_binding_and_transport(source, monkeypatch, forge, ending, item, fault, guard_case=None, done=False, untracked_instructions=False):
    import json
    from urllib.parse import parse_qs, urlsplit
    from shantytown import cli, pr_preflight as p
    root, ws, rec = source
    if untracked_instructions:
        _track_no_instructions(ws, rec)
        eph.write(root, rec)
    # Preflight refreshes the base before scanning; keep that fetch real and local.
    remote = ws.parent / 'origin.git'
    git(ws, 'clone', '--bare', str(ws), str(remote))
    git(ws, 'remote', 'add', 'origin', str(remote))
    from types import SimpleNamespace
    from shantytown import publication_text as guard
    visibility, payload = guard_case or ('private', 'clean')
    monkeypatch.setattr(guard, 'policy', lambda: SimpleNamespace(
        publication_denylist={'tracker-id': r'example-ticket'}, publication_item_prefix='',
        # The matrix's public Forgejo rows are a deployment-declared public repository.
        publication_public_forgejo_repos=(rec['repo'].lower(),)))
    content = {'inventory': 'changed', 'clean': 'changed', 'tracker': 'example-ticket',
               'digest': 'value ' + 'ab' * 32,
               'secret': 'gh' + 'p_' + 'A' * 30}[payload]
    (ws / 'module.py').write_text(content + '\n')
    if payload == 'inventory':
        import hashlib
        from test_publication_text import COMPATIBILITY_LINES
        source_text = '\n'.join(COMPATIBILITY_LINES) + '\n'
        (ws / 'contract.yml').write_text(source_text)
        inventory = ws / guard._INVENTORY
        inventory.parent.mkdir(parents=True)
        inventory.write_text(json.dumps(dict(version=1, files={'contract.yml': dict(
            reason='Compatibility contract', lines={hashlib.sha256(line.encode()).hexdigest(): 1
                                                   for line in COMPATIBILITY_LINES})}), indent=2))
    head = checkpoint.snapshot(rec)
    if done:
        git(ws, 'commit', '-q', '--amend', '-m', 'fix(module): finish the change')
        head = git(ws, 'rev-parse', 'HEAD')
    base = rec['worktree_base_sha']
    branch = f"wt/{rec['name']}"
    rec.update(item=item, forge=forge, harness='codex', administrator='admin')
    eph.write(root, rec)
    calls, writes, pushes = [], [], []
    visible = fault in ('base', 'changed', 'existing')
    repo = rec['repo']
    origin = f'https://github.com/{repo}.git' if forge == GITHUB else f'git@git.example:{repo}.git'
    if fault == 'origin':
        origin = f'https://undeclared.example/{repo}.git'
    if fault == 'repo':
        origin = origin.replace(repo, 'other/repo')
    monkeypatch.setenv('SHANTY_FORGE_URL', 'http://forge.example')
    monkeypatch.setenv('SHANTY_FORGE_HOST_ALIASES', 'git.example')
    monkeypatch.setenv('SHANTY_FORGE_TOKEN', 'test-token')
    info = dict(number=7, state='open', draft=True, author_association='OWNER',
                html_url=f'https://github.com/{repo}/pull/7' if forge == GITHUB
                else f'http://forge.example/{repo}/pulls/7',
                head=dict(ref=branch, sha=head, repo={'full_name': repo}),
                base=dict(ref='main', sha=base, repo={'full_name': repo}))

    def read_git(tree, *args):
        nonlocal visible
        if args[0] == 'push':
            pushes.append(args)
            visible = True
            return ''
        if args[0] == 'ls-remote':
            if args[-1] != f'refs/heads/{branch}' or not visible:
                return ''
            return f'{head}\trefs/heads/{branch}'
        if args[0] == 'remote':
            return origin
        return p_git(tree, *args)

    p_git = p.git
    monkeypatch.setattr(p, 'git', read_git)
    monkeypatch.setattr('shantytown.publication_text.check_push', lambda *a, **kw: None)

    def request(path, body=None, *, method=None):
        calls.append(path)
        tail = urlsplit(path).path.removeprefix(f'repos/{repo}/')
        if path == f'repos/{repo}':
            return dict(id=123, full_name=repo, visibility=visibility, private=visibility == 'private', internal=visibility == 'internal')
        if tail.startswith(('git/ref/heads/', 'branches/')):
            assert tail.startswith('git/ref/heads/' if forge == GITHUB else 'branches/')
            if fault in ('auth', 'forbidden', 'rate'):
                raise p.GitHubError('GET', path, 1, {'auth': 401, 'forbidden': 403, 'rate': 429}[fault], 'refused')
            if fault == 'transport':
                raise OSError('transport unavailable')
            if fault == 'malformed':
                return {}
            if fault == 'base' and tail.endswith('/main'):
                raise p.GitHubError('GET', path, 1, 404, 'missing base')
            if not tail.endswith('/main') and not visible:
                raise p.GitHubError('GET', path, 1, 422 if forge == GITHUB else 404, 'missing branch')
            sha = base if tail.endswith('/main') or fault == 'changed' else head
            return {'object': {'sha': sha}} if forge == GITHUB else {'commit': {'id': sha}}
        if body is not None:
            assert tail == 'pulls' and method in (None, 'POST')
            writes.append(body)
            return None if fault == 'lost' else info
        if tail == 'pulls/7':
            return None if fault == 'lost' else info
        if tail == 'pulls':
            return [info] if writes and parse_qs(urlsplit(path).query)['page'] == ['1'] else []
        if tail.startswith('labels'):
            return []
        raise AssertionError(path)

    if forge == GITHUB:
        real_run = subprocess.run
        def run(argv, **kwargs):
            if argv[:2] != ['gh', 'api']:
                return real_run(argv, **kwargs)
            method, path = argv[3:5] if argv[2] == '--method' else ('GET', argv[2])
            body = json.loads(kwargs['input']) if kwargs.get('input') else None
            try:
                value = request(path, body, method=method)
            except p.GitHubError as error:
                return subprocess.CompletedProcess(argv, 1, '', f'not found (HTTP {error.status})')
            return subprocess.CompletedProcess(argv, 0, json.dumps(value), '')
        monkeypatch.setattr(p.subprocess, 'run', run)
    else:
        monkeypatch.setattr(p.ForgejoAPI, '__call__', lambda self, *a, **kw: request(*a, **kw))
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    comments, events, evidence = [], [], []
    denied = (visibility == 'unknown' and not done or payload == 'secret'
              or (visibility == 'public' and payload in ('tracker', 'digest')))

    def publish():
        if ending:
            verdict = 'done' if done else 'blocked'
            result, _ = eph.finish(root, rec['name'], verdict, SUMMARY if done else '', 'report',
                                   persist_event=lambda **event: events.append(event),
                                   comment=lambda *a: comments.append(a),
                                   create_evidence=lambda job, text: evidence.append(text) or 'run-1',
                                   schedule_teardown=lambda *a: None, now=2)
            assert result['result']['verdict'] == verdict
            if fault in (None, 'existing') and not denied:
                assert result['end_publication']['state'] == ('published' if done else 'pushed'), result['end_publication']
            return result
        return checkpoint.publish(rec, head, api=cli._publication_api(rec))

    final = done and ending

    def remote_head():
        out = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', '--verify', '-q',
                              f'refs/heads/{branch}'], capture_output=True, text=True).stdout.strip()
        return out or None

    if not final:
        # aegis-b3d9: an unfinished checkpoint pushes the job branch and opens
        # NO pull request. Faults in PR-only reads cannot stop it; the item,
        # origin identity and public-text gates still refuse before any push.
        refused = denied or fault in ('origin', 'repo')
        if ending:
            result = publish()
            outcome = result['end_publication']
            assert len(comments) == 1 and comments[0][0] == item
            body = comments[0][1]
            assert len(events) == 1 and events[0]['item'] == item
            assert events[0]['detail'].endswith(body)
            if refused:
                assert 'Checkpoint:' not in body
                assert outcome['state'] == 'unpublished', outcome
                assert checkpoint.preserve(root, result, api=None) == ''
            else:
                assert f'Checkpoint: {branch}. SHA: {head}.' in body
                assert 'PR:' not in body
                assert outcome == {'state': 'pushed', 'head': head, 'branch': branch}, outcome
                assert 'pr' not in result or not result['pr']
        elif refused:
            with pytest.raises((p.Refused, eph.Refused, OSError)):
                publish()
        else:
            receipt = publish()
            assert receipt == {'repo': repo, 'branch': branch, 'head': head, 'verified': True,
                               'pr': None, 'branch_only': True}
        assert writes == [] and not any(urlsplit(c).path.endswith('/pulls') for c in calls)
        # The fixture's bare clone already carries the job branch at its base commit.
        assert (remote_head() == head) is (not refused)
        return
    if fault not in (None, 'existing') or denied:
        result = publish()
        assert result['end_publication']['state'] == 'unpublished'
        first = result['end_publication']
        assert checkpoint.preserve(root, result, api=None) == ''
        assert eph.read(root, rec['name'])['end_publication'] == first
        assert len(writes) == (1 if fault == 'lost' else 0)
        return
    result = publish()
    receipt = result['publication']
    assert receipt['verified'] and receipt['head'] == head
    assert receipt['branch'] == branch and receipt['pr'] == 7
    assert len(writes) == 1
    # A DONE ending pushes the branch itself first, so the PR opens on that exact head.
    assert remote_head() == head
    assert writes[0]['draft'] is False and writes[0]['base'] == 'main'
    assert (('Bead: ' + item) in writes[0]['body']) == (visibility in ('private', 'internal'))
    assert writes[0]['title'] == 'fix(module): finish the change'
    if visibility in ('public', 'unknown'):
        assert SUMMARY not in writes[0]['body']
        assert 'module.py' in writes[0]['body']
        assert writes[0]['title'] in writes[0]['body']
        assert 'Tests: see the checks of this pull request' in writes[0]['body']
        assert SUMMARY in evidence[0] and 'Evidence: run-1' in comments[0][1]
    else:
        assert writes[0]['body'].startswith(SUMMARY)
    assert result['end_publication'].get('final') is True
    if receipt.get('authorship', '').startswith('NOT recorded:'):
        assert 'auto-merge will refuse' in events[0]['detail']
    assert any('wt%2F' in path for path in calls)
    if untracked_instructions:
        # Reported, never committed: the PR head is the tested head alone.
        assert result['end_publication']['uncommitted'] == ['AGENTS.md', 'CLAUDE.md']
        assert 'left uncommitted (st tooling block only): AGENTS.md, CLAUDE.md' in result['result']['summary']
        assert 'Left uncommitted (st tooling block only): AGENTS.md, CLAUDE.md.' in comments[0][1]
        assert git(ws, 'status', '--porcelain', '--untracked-files=all') == '?? AGENTS.md\n?? CLAUDE.md'
        assert git(ws, 'ls-tree', '--name-only', head, 'AGENTS.md', 'CLAUDE.md') == ''


def test_ending_adapter_construction_failure_still_records_result_and_teardown(source, monkeypatch):
    from shantytown import forge_lifecycle
    root, ws, rec = source
    # Real unfinished work, so the ending path reaches adapter construction.
    (ws / 'module.py').write_text('unfinished\n')
    def unavailable(*args, **kwargs):
        raise eph.Refused('authentication unavailable')
    monkeypatch.setattr(forge_lifecycle, 'api', unavailable)
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    monkeypatch.setattr(eph, 'notify', lambda *a, **kw: [])
    teardown = []
    result, _ = eph.finish(root, rec['name'], 'blocked', 'original result', 'report',
                           persist_event=lambda *a: None, comment=lambda *a: None,
                           schedule_teardown=teardown.append, now=2)
    assert result['result']['verdict'] == 'blocked'
    # Missing forge credentials are a known refusal, recorded as unpublished.
    assert 'end publication: unpublished; Refused' in result['result']['summary']
    assert teardown == [rec['name']]


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
@pytest.mark.parametrize('ending', [False, True])
@pytest.mark.parametrize('visibility,payload', [
    ('public', 'tracker'), ('internal', 'tracker'), ('private', 'tracker'),
    ('public', 'digest'), ('internal', 'digest'), ('private', 'digest'),
    ('public', 'secret'), ('private', 'secret'), ('internal', 'secret'),
    ('unknown', 'clean'), ('public', 'clean'), ('public', 'inventory'),
])
def test_checkpoint_and_finish_visibility_secret_matrix(source, monkeypatch, forge, ending, visibility, payload):
    test_checkpoint_real_preflight_preserves_binding_and_transport(
        source, monkeypatch, forge, ending, 'project-new', None, (visibility, payload))


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
@pytest.mark.parametrize('fault', [None, 'existing'])
@pytest.mark.parametrize('visibility', ['private', 'public', 'unknown'])
def test_done_ending_without_pr_creates_final_conventional_pr(source, monkeypatch, forge, fault, visibility):
    test_checkpoint_real_preflight_preserves_binding_and_transport(
        source, monkeypatch, forge, True, 'project-new', fault, (visibility, 'clean'), done=True)


def _track_no_instructions(ws, rec):
    """Reshape the fixture as a repository that tracks no AGENTS.md or CLAUDE.md,
    then project st's block the way provisioning does: both files untracked."""
    from shantytown.tooling import instruction_text
    git(ws, 'rm', '-q', 'AGENTS.md')
    git(ws, 'commit', '-q', '--amend', '-m', 'initial')
    rec['worktree_base_sha'] = git(ws, 'rev-parse', 'HEAD')
    git(ws, 'branch', '-f', 'main', 'HEAD')
    for name in ('AGENTS.md', 'CLAUDE.md'):
        (ws / name).write_text(instruction_text('', 'projected tooling'))


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_ending_opens_pr_with_provisioned_untracked_instruction_files(source, monkeypatch, forge):
    """A DONE job in a repository that tracks no instruction files used to end
    'unpublished' because provisioning's untracked AGENTS.md/CLAUDE.md were
    taken for uncommitted source; the PR now opens at the tested head."""
    test_checkpoint_real_preflight_preserves_binding_and_transport(
        source, monkeypatch, forge, True, 'project-new', None, ('private', 'clean'), done=True,
        untracked_instructions=True)


def test_snapshot_leaves_provisioned_untracked_instruction_files_and_reports_them(source):
    _, ws, rec = source
    _track_no_instructions(ws, rec)
    (ws / 'module.py').write_text('unfinished\n')
    left = []
    head = checkpoint.snapshot(rec, left=left)
    assert left == ['AGENTS.md', 'CLAUDE.md']
    assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'
    assert git(ws, 'ls-tree', '--name-only', head, 'AGENTS.md', 'CLAUDE.md') == ''


@pytest.mark.parametrize('content', [
    f'# my own rules\n\n{BEGIN}\nprojected tooling\n{END}\n',  # a real edit beside the block
    '# my own rules\n',                                           # no block at all
    '',                                                            # empty
])
def test_untracked_instruction_file_with_real_content_still_refuses(source, content):
    from shantytown import pr_preflight as p
    _, ws, rec = source
    _track_no_instructions(ws, rec)
    (ws / 'AGENTS.md').write_text(content)
    with pytest.raises(eph.Refused, match='instruction changes need an explicit source commit'):
        checkpoint.snapshot(rec)
    assert git(ws, 'rev-parse', 'HEAD') == rec['worktree_base_sha']
    with pytest.raises(p.Refused):
        p.require_clean_source(ws)


def test_provisioned_untracked_instruction_files_pass_the_clean_source_gate(source):
    from shantytown import pr_preflight as p
    _, ws, rec = source
    _track_no_instructions(ws, rec)
    p.require_clean_source(ws)


def test_untracked_instruction_symlink_still_refuses(source):
    from shantytown import pr_preflight as p
    _, ws, rec = source
    _track_no_instructions(ws, rec)
    (ws / 'CLAUDE.md').unlink()
    (ws / 'CLAUDE.md').symlink_to('AGENTS.md')
    with pytest.raises(p.Refused):
        p.require_clean_source(ws)


@pytest.mark.parametrize('failure', [None, 'token=SENTINEL'])
def test_done_ending_declares_the_job_as_the_new_prs_author_agent(source, monkeypatch, failure):
    """A review can only arm auto-merge when the PR names its author agent.
    The ending opened PRs without that fact, so every approval stranded."""
    root, _, rec = source
    seen = []

    def record(result, *, root=None, actor=None, **kw):
        seen.append((root, actor))
        if failure:
            raise OSError(failure)
        return f'recorded PR authoredByAgent {actor}'
    monkeypatch.setattr(checkpoint.preflight, 'record_authorship', record)
    test_checkpoint_real_preflight_preserves_binding_and_transport(
        source, monkeypatch, 'github', True, 'project-new', None, ('private', 'clean'), done=True)
    saved = eph.read(root, rec['name'])
    assert seen == [(root, rec['name'])]
    assert saved['end_publication']['state'] == 'published'
    assert saved['end_publication']['authorship'] == (
        'NOT recorded: author recording failed (OSError): I/O error' if failure else
        f"recorded PR authoredByAgent {rec['name']}")
    assert saved['publication']['authorship'] == saved['end_publication']['authorship']


def test_done_missing_node_warns_without_retracting_pr(source, monkeypatch, capsys):
    root, _, rec = source
    (root / 'shantytown.toml').write_text('[ephemeral]\nverdict_graph = "urn:test:verdicts"\n')
    test_checkpoint_real_preflight_preserves_binding_and_transport(
        source, monkeypatch, 'github', True, 'project-new', None, ('private', 'clean'), done=True)
    saved = eph.read(root, rec['name'])
    note = 'NOT recorded: create result missing node_id'
    assert 'ERROR authorship NOT recorded for owner/repo#7: create result missing node_id' in capsys.readouterr().err
    assert saved['publication']['authorship'] == saved['end_publication']['authorship'] == note
    assert f'authorship {note}; auto-merge will refuse' in saved['result']['summary']


def _existing_pr(source, monkeypatch, forge, *, draft=True, readback=None, visibility='public',
                 title=None, marker='WIP: ', markers=('wip:', '[wip]'), body=checkpoint.WIP_BODY):
    """A job PR already published as the WIP draft, at the tested head.

    On Forgejo the draft flag follows the title and the instance's configured
    work-in-progress markers (case-insensitive), as the forge computes it."""
    from types import SimpleNamespace
    from shantytown import publication_text as guard, task_publication
    root, ws, rec = source
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    branch = f"wt/{rec['name']}"
    rec.update(forge=forge, pr=7, publication_binding=dict(repo=rec['repo'], pr=7, branch=branch, head=head))
    monkeypatch.setattr(guard, 'policy', lambda: SimpleNamespace(
        publication_denylist={'tracker-id': r'example-ticket'}, publication_item_prefix='',
        publication_public_forgejo_repos=(rec['repo'].lower(),)))
    monkeypatch.setattr(guard, 'item_checker', lambda: None)
    pushed = []
    monkeypatch.setattr(task_publication, 'publish', lambda record, h, **kw: pushed.append(h) or dict(
        repo=record['repo'], pr=7, branch=branch, head=h, verified=True))
    title = (marker if forge == FORGEJO and draft else '') + (title or checkpoint.WIP_TITLE)
    pull = dict(number=7, state='open', draft=draft, node_id='PR_node7', title=title,
                body=body, head=dict(ref=branch, sha=head, repo={'full_name': rec['repo']}),
                base=dict(ref='main', repo={'full_name': rec['repo']}))
    writes = []

    def api(path, body=None, *, method=None):
        if path == f"repos/{rec['repo']}":
            return dict(id=1, full_name=rec['repo'], visibility=visibility,
                        private=visibility == 'private', internal=False)
        if path == 'graphql':
            writes.append(('graphql', body))
            pull['draft'] = False
            return {'data': {}}
        assert path == f"repos/{rec['repo']}/pulls/7"
        if body is None:
            return {**pull, **(readback or {})} if writes else dict(pull)
        assert method == 'PATCH'
        writes.append(('patch', body))
        pull.update(body)
        if forge == FORGEJO:
            pull['draft'] = pull['title'].lower().startswith(tuple(markers))
        return dict(pull)
    return root, rec, head, api, writes, pushed


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_ending_updates_existing_wip_draft(source, monkeypatch, forge):
    root, rec, head, api, writes, pushed = _existing_pr(source, monkeypatch, forge)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    # Already published at this head: a DONE ending must still finalize metadata.
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published', note
    assert pushed == [head]
    assert writes[0][0] == 'patch'
    assert writes[0][1]['title'] == 'fix(module): finish the change'
    assert 'module.py' in writes[0][1]['body'] and SUMMARY not in writes[0][1]['body']
    if forge == GITHUB:
        # The ready_for_review event is what reruns CI on the final title.
        assert writes[1][0] == 'graphql' and 'markPullRequestReadyForReview' in writes[1][1]['query']
        assert writes[1][1]['variables'] == {'id': 'PR_node7'}
    assert len(writes) == (2 if forge == GITHUB else 1)
    saved = eph.read(root, rec['name'])
    assert saved['end_publication']['final'] is True
    path = eph.ledger_dir(root) / (rec['name'] + eph.BINDING_SUFFIX)
    assert path.exists() == (forge == GITHUB)


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
@pytest.mark.parametrize('verdict', ['blocked', 'partial', None])
def test_non_done_ending_keeps_existing_draft_untouched(source, monkeypatch, forge, verdict):
    root, rec, head, api, writes, pushed = _existing_pr(source, monkeypatch, forge)
    receipt = checkpoint.publish(rec, head, api=api, verdict=verdict, summary=SUMMARY)
    assert pushed == [head] and writes == [] and 'final' not in receipt


def test_blocked_ending_without_pr_pushes_the_branch_only(source, monkeypatch):
    root, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('opened a PR'))

    def push(record, at, **kwargs):
        return {'repo': record['repo'], 'branch': f"wt/{record['name']}", 'head': at,
                'verified': True, 'pr': None, 'branch_only': True}
    monkeypatch.setattr(checkpoint, 'push_branch', push)
    note = checkpoint.preserve(root, rec, api=lambda *a, **k: pytest.fail('PR API'), verdict='blocked')
    saved = eph.read(root, rec['name'])
    head = git(ws, 'rev-parse', 'HEAD')
    assert note == f"end publication: pushed wt/{rec['name']} at {head}; no PR until done"
    assert saved['end_publication'] == {'state': 'pushed', 'head': head, 'branch': f"wt/{rec['name']}"}
    assert not saved.get('pr') and 'publication_binding' not in saved


def test_respawn_resumes_a_branch_only_checkpoint(source):
    root, _, rec = source
    rec.update(result={'verdict': 'blocked'},
               branch_checkpoint={'repo': rec['repo'], 'branch': f"wt/{rec['name']}", 'head': 'c' * 40})
    eph.write(root, rec)
    new = {**rec, 'name': 'eph-task-def456', 'publication': None, 'result': None}
    checkpoint.resume(root, new)
    assert 'pr' not in new and new['resumed_from'] == rec['name']
    assert new['resume_branch'] == {'branch': f"wt/{rec['name']}", 'head': 'c' * 40}
    import time
    text = eph.prompt({**new, 'state': eph.LIVE, 'task_publish_first': True, 'harness': 'claude',
                       'administrator': 'admin', 'deadline': time.time() + 600, 'max_turns': 40,
                       'worktree_of': rec['repo']})
    assert f"branch wt/{rec['name']} at {'c' * 40}" in text
    assert 'opens no PR' in text and 'publishes a draft' not in text


@pytest.mark.parametrize('subject', ['wip(task): preserve unfinished source changes',
                                     'Finish the change', 'fix:no space', 'feature: new'])
@pytest.mark.parametrize('pr', [None, 7])
def test_done_with_non_conventional_head_refuses_before_forge_io(source, monkeypatch, subject, pr):
    from shantytown import task_publication
    root, ws, rec = source
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', subject)
    head = git(ws, 'rev-parse', 'HEAD')
    if pr:
        rec['pr'] = pr
    monkeypatch.setattr(task_publication, 'publish', lambda *a, **k: pytest.fail('pushed'))
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('created'))
    forge = lambda *a, **k: pytest.fail('forge contacted')
    with pytest.raises(eph.Refused, match='not a conventional'):
        checkpoint.publish(rec, head, api=forge, verdict='done', summary=SUMMARY)
    # Through the ending, the refusal is the recorded reason, not a WIP fallback.
    note = checkpoint.preserve(root, rec, api=forge, verdict='done', summary=SUMMARY)
    assert note.startswith('end publication: unpublished; Refused: DONE publication refused')


def test_done_with_empty_summary_refuses(source, monkeypatch):
    _, ws, rec = source
    git(ws, 'commit', '-q', '--allow-empty', '-m', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    with pytest.raises(eph.Refused, match='summary is empty'):
        checkpoint.publish(rec, head, api=lambda *a, **k: pytest.fail('forge'), verdict='done', summary='  ')


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_body_with_tracker_id_is_sanitized_not_refused(source, monkeypatch, forge):
    """Two finished jobs stayed 'preserve source progress' drafts because the
    guard refused a summary naming a tracker item; CI then failed on the title."""
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    checkpoint.declare_metadata(rec, None, 'Fixed example-ticket today.')
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published', note
    patch = writes[0][1]
    assert patch['title'] == 'fix(module): finish the change'
    assert patch['body'] == 'Fixed [redacted] today.'
    saved = eph.read(root, rec['name'])['end_publication']
    assert saved['final'] is True and saved['redacted'] == ['configured-tracker-id']


def test_done_title_with_tracker_id_is_sanitized_and_passes_title_lint(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    receipt = checkpoint.finalize(rec, dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head),
                                  'fix(example-ticket): finish the change', SUMMARY, api=api)
    assert writes[0][1]['title'] == 'fix([redacted]): finish the change'
    assert receipt['redacted'] == ['configured-tracker-id'] and _title_lint().valid(writes[0][1]['title'])


def test_redaction_still_refuses_what_it_cannot_remove(source, monkeypatch):
    """The sanitizer re-scans its own output: a guard that cannot fail proves nothing."""
    from shantytown import publication_text as guard
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    real = guard.findings
    calls = []

    def stuck(fields, **kw):
        calls.append(kw.get('spans'))
        hits = real(fields, **kw)
        return [] if kw.get('spans') else hits or [('PR body', 'stuck', 1, 1)]
    monkeypatch.setattr(guard, 'findings', stuck)
    with pytest.raises(eph.Refused, match='public publication refused'):
        checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes == [] and None in calls


def test_done_skips_lint_valid_checkpoint_subject(source):
    _, ws, rec = source
    # docs and chore rank equal, so without the filter the newer copied
    # placeholder would title the PR.
    git(ws, 'commit', '--allow-empty', '-qm', 'docs(module): explain the change')
    git(ws, 'commit', '--allow-empty', '-qm', checkpoint.WIP_TITLE)
    head = git(ws, 'rev-parse', 'HEAD')
    assert checkpoint.final_metadata(rec, head, SUMMARY)[0] == 'docs(module): explain the change'


def test_done_refuses_when_only_the_checkpoint_subject_qualifies(source):
    _, ws, rec = source
    git(ws, 'commit', '--allow-empty', '-qm', checkpoint.WIP_TITLE)
    head = git(ws, 'rev-parse', 'HEAD')
    with pytest.raises(eph.Refused, match='not a conventional'):
        checkpoint.final_metadata(rec, head, SUMMARY)


def test_pr_title_ignores_placeholder_among_equal_rank_subjects():
    assert checkpoint.pr_title([checkpoint.WIP_TITLE, 'test(module): cover it']) == 'test(module): cover it'
    assert checkpoint.pr_title([checkpoint.WIP_TITLE]) == ''


def test_done_uses_jobs_conventional_subject_below_the_snapshot_commit(source):
    _, ws, rec = source
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    (ws / 'module.py').write_text('leftover\n')
    head = checkpoint.snapshot(rec)
    assert git(ws, 'log', '-1', '--format=%s') == 'wip(task): preserve unfinished source changes'
    assert checkpoint.final_metadata(rec, head, SUMMARY)[0] == 'fix(module): finish the change'


def _title_lint():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / 'scripts/check-pr-title.py'
    spec = importlib.util.spec_from_file_location('pr_title_lint', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_checkpoint_placeholder_title_passes_the_pr_title_lint():
    lint = _title_lint()
    assert lint.valid(checkpoint.WIP_TITLE)
    # The lint can say no: the previous placeholder reddened every CI job.
    assert not lint.valid('wip(task): preserve source progress')


@pytest.mark.parametrize('readback', [{'draft': True}, {'title': checkpoint.WIP_TITLE}, {'body': 'other'},
                                      {'head': {'ref': 'elsewhere', 'sha': 'c' * 40, 'repo': {'full_name': 'owner/repo'}}}])
def test_done_finalization_read_back_must_match(source, monkeypatch, readback):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', readback=readback)
    with pytest.raises(eph.Refused, match='read-back UNKNOWN|binding moved'):
        checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes


def test_moved_head_at_final_read_back_creates_no_binding(source, monkeypatch):
    _, _, job = source
    moved = {'head': {'ref': f"wt/{job['name']}", 'sha': 'c' * 40, 'repo': {'full_name': job['repo']}}}
    root, rec, _, api, writes, _ = _existing_pr(source, monkeypatch, 'github', readback=moved)
    eph.write(root, rec)
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert writes and 'unpublished' in note and 'binding moved' in note
    assert not (eph.ledger_dir(root) / (rec['name'] + eph.BINDING_SUFFIX)).exists()


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_on_private_target_keeps_item_link_in_final_body(source, monkeypatch, forge):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge, visibility='private')
    checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes[0][1]['body'] == SUMMARY + '\n\n' + 'Be' + 'ad: ' + rec['item']


# --- a job sets its own PR title/body through publication (aegis-n27d.8.2 M1) ---

BODY = 'Pre-existing failures\n\n- tests/test_x.py::test_y pre-existing on base'


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_metadata_update_sets_body_and_title_without_touching_draft(source, monkeypatch, forge):
    """15 jobs in three days ended blocked because gh pr edit is forbidden to
    jobs while the prompt required a PR body section."""
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    got = checkpoint.update_metadata(rec, receipt, 'fix(module): finish the change', BODY, api=api)
    assert got['metadata'] == ['body', 'title'] and got['head'] == head
    assert [w[0] for w in writes] == ['patch']                     # no ready-for-review mutation
    # On Forgejo the WIP: prefix is the draft flag, so the retitle keeps it.
    assert writes[0][1]['title'] == ('WIP: ' if forge == FORGEJO else '') + 'fix(module): finish the change'
    assert api(f"repos/{rec['repo']}/pulls/7")['draft'] is True
    assert writes[0][1]['body'].startswith(BODY)


def test_metadata_update_runs_the_guard_and_title_rule_before_any_write(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    with pytest.raises(eph.Refused, match='conventional'):
        checkpoint.update_metadata(rec, receipt, 'wip(task): more', None, api=api)
    with pytest.raises(eph.Refused, match='nonempty'):
        checkpoint.update_metadata(rec, receipt, None, '   ', api=api)
    assert writes == []
    assert checkpoint.update_metadata(rec, receipt, None, None, api=api) is receipt


def test_metadata_update_redacts_tracker_ids_instead_of_refusing(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    got = checkpoint.update_metadata(rec, receipt, None, 'Fixed example-ticket today.', api=api)
    assert writes == [('patch', {'body': 'Fixed [redacted] today.'})]
    assert got['redacted'] == ['configured-tracker-id']


def test_metadata_update_refuses_when_the_head_moved(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head='d' * 40, verified=True)
    with pytest.raises(eph.Refused, match='head moved'):
        checkpoint.update_metadata(rec, receipt, None, BODY, api=api)
    assert writes == []


# --- a DONE ending keeps a PR body the job set during its run ---

NOTES = 'Deployment values to set BEFORE install\n\n- set the example value first'


def _job_set_body(source, monkeypatch, forge='github', body=NOTES, visibility='public'):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge, draft=False, title=FEAT,
                                                   visibility=visibility)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    checkpoint.update_metadata(rec, receipt, None, body, api=api)
    rec['publication'] = receipt
    eph.write(root, rec)
    writes.clear()
    return root, rec, head, api, writes


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_ending_keeps_a_body_the_job_set_without_the_summary(source, monkeypatch, forge):
    """A job wrote deployment values into its existing PR's body; the DONE
    ending replaced the whole body with the report summary and they were lost."""
    root, rec, head, api, writes = _job_set_body(source, monkeypatch, forge)
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published', note
    want = NOTES
    assert writes == []
    assert api(f"repos/{rec['repo']}/pulls/7")['body'] == want
    assert 'body_kept' in eph.read(root, rec['name'])['publication']


def test_kept_body_replaces_an_earlier_summary_section_and_the_item_link():
    first = checkpoint.kept_body(NOTES + '\n\nBead: project-sample', 'first summary')
    assert first == f'{NOTES}\n\n{checkpoint.SUMMARY_SECTION}\n\nfirst summary'
    # A second ending on the same PR replaces its section instead of stacking.
    assert checkpoint.kept_body(first + '\n\nBead: project-sample', 'second') == (
        f'{NOTES}\n\n{checkpoint.SUMMARY_SECTION}\n\nsecond')
    assert checkpoint.kept_body('Bead: project-sample', 'summary') is None
    assert checkpoint.kept_body('', 'summary') is None


QUOTED = (
    'Install notes.\n\n'
    'The ending adds a section headed:\n\n'
    '## Result summary\n\n'
    'Deployment values to set BEFORE install: A=1.\n\n'
    '```markdown\n'
    f'{checkpoint.SUMMARY_MARKER}\n'
    '## Result summary\n'
    '```\n\n'
    '~~~~\n'
    f'{checkpoint.SUMMARY_MARKER}\n'
    '~~~\n'
    '~~~~\n\n'
    '## Result summary\n\n'
    'A second report section of the job itself.'
)


def test_kept_body_keeps_the_heading_in_prose_and_a_marker_in_code_blocks():
    """Cutting at the first '## Result summary' lost the deployment values the
    job wrote after quoting the heading; only st's own marker line, outside a
    fenced block, starts the section an ending replaces."""
    first = checkpoint.kept_body(QUOTED, 'first')
    assert first == f'{QUOTED}\n\n{checkpoint.SUMMARY_SECTION}\n\nfirst'
    second = checkpoint.kept_body(first + '\n\nBead: project-sample', 'second')
    assert second == f'{QUOTED}\n\n{checkpoint.SUMMARY_SECTION}\n\nsecond'
    # st's section appears once beyond the job's own quoted copy.
    sec = checkpoint.SUMMARY_SECTION
    assert second.count(sec) == QUOTED.count(sec) + 1


def test_kept_body_without_a_marker_leaves_the_job_body_whole():
    body = 'Notes.\n\n## Result summary\n\nThe job wrote this one.'
    assert checkpoint.kept_body(body, 'summary') == (
        f'{body}\n\n{checkpoint.SUMMARY_SECTION}\n\nsummary')


def test_kept_body_cuts_at_the_marker_when_no_fence_hides_it():
    """The red case: a body whose only marker is st's loses that section."""
    body = f'Notes.\n\n{checkpoint.SUMMARY_SECTION}\n\nold summary'
    assert checkpoint.kept_body(body, 'new') == f'Notes.\n\n{checkpoint.SUMMARY_SECTION}\n\nnew'
    open_fence = f'Notes.\n\n```\n{checkpoint.SUMMARY_MARKER}\nold'
    assert checkpoint.kept_body(open_fence, 'new') == (
        f'Notes.\n\n```\n```\n\n{checkpoint.SUMMARY_SECTION}\n\nnew')


def test_kept_body_on_a_private_target_carries_one_item_link(source, monkeypatch):
    root, rec, head, api, writes = _job_set_body(source, monkeypatch, visibility='private')
    # The job's own body write on a private target appended the item link.
    assert api(f"repos/{rec['repo']}/pulls/7")['body'] == NOTES + '\n\nBead: ' + rec['item']
    receipt = checkpoint.finalize(rec, rec['publication'], FEAT, SUMMARY, api=api)
    body = api(f"repos/{rec['repo']}/pulls/7")['body']
    assert receipt['final'] is True and body.startswith(NOTES)
    assert body.count('Bead: ') == 1 and body.endswith(SUMMARY + '\n\nBead: ' + rec['item'])


def test_placeholder_on_an_existing_pr_gets_a_file_list(source, monkeypatch):
    """Without the job's own body write there is nothing of its to keep."""
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    assert checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY) == (
        'end publication: published')
    assert 'module.py' in writes[0][1]['body'] and SUMMARY not in writes[0][1]['body']


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
@pytest.mark.parametrize('draft', [True, False])
def test_repair_preserves_authored_body(source, monkeypatch, forge, draft):
    body = checkpoint.WIP_BODY + '\r\n' + NOTES + '  \r\n'
    root, rec, head, api, writes, _ = _existing_pr(
        source, monkeypatch, forge, draft=draft, title=FEAT, body=body)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note.startswith('end publication: published')
    assert writes == []
    pull = api(f"repos/{rec['repo']}/pulls/7")
    assert pull['body'] == body
    assert pull['draft'] is draft
    checkpoint.finalize(rec, rec['publication'], FEAT, 'Another repair.', api=api)
    assert writes == []
    assert api(f"repos/{rec['repo']}/pulls/7")['body'] == body


@pytest.mark.parametrize('body', [None, '', '  ', checkpoint.WIP_BODY])
@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_repair_fills_empty_or_checkpoint_body(source, monkeypatch, body, forge):
    _, rec, head, api, writes, _ = _existing_pr(
        source, monkeypatch, forge, draft=False, title=FEAT, visibility='private', body=body)
    receipt = dict(pr=7, branch=f"wt/{rec['name']}", head=head)
    if body:
        api(f"repos/{rec['repo']}/pulls/7", {'body': body + '\n\nBead: ' + rec['item']}, method='PATCH')
        writes.clear()
    report = SUMMARY + ' SKIPPED: per-job Shuttle key check (source-only work)'
    title, generated = checkpoint.final_metadata(rec, head, report)
    checkpoint.finalize(rec, receipt, title, generated, api=api)
    assert writes == [('patch', {'body': SUMMARY + '\n\nBead: ' + rec['item']})]


@pytest.mark.parametrize(('report', 'expected'), [
    ('Fixed recovery. 12 tests passed. SKIPPED: per-job Shuttle key check (source-only work)',
     'Fixed recovery. 12 tests passed.'),
    ('Fixed task-order error.', 'Fixed task-order error.'),
    ('Fixed task-order error. 12 tests passed.', 'Fixed task-order error. 12 tests passed.'),
    ('Fixed recovery. publication receipt retained: verified. 12 tests passed.',
     'Fixed recovery. 12 tests passed.'),
    ('Fixed recovery. publication recorded; tested head abc, published head def: '
     '1 commit(s) after the tested head, docs-only delta: docs/cli.md. 12 tests passed.',
     'Fixed recovery. 12 tests passed.'),
    ('publication receipt retained: publication receipt branch differs', 'fix(module): finish the change'),
    ('task-order UNKNOWN. Hook pairing UNKNOWN.', 'fix(module): finish the change'),
    ('publication recorded; tested head abc, published head def: '
     '2 commit(s) after the tested head, UNTESTED code delta: one.py, two.py',
     'fix(module): finish the change'),
    ('Fixed hook pairing error handling.', 'Fixed hook pairing error handling.'),
    ('Fixed task-order reporting', 'Fixed task-order reporting'),
    ('Fixed task-order error handling.', 'Fixed task-order error handling.'),
    ('Fixed deployment preflight and internal gates.', 'Fixed deployment preflight and internal gates.'),
    ('Fixed recovery. Internal gate: passed. 12 tests passed. Hook pairing UNKNOWN.',
     'Fixed recovery. 12 tests passed.'),
    ('Fixed recovery. publication recorded; tested head abc, published head def: details',
     'Fixed recovery.'),
    ('SKIPPED: per-job Shuttle key check (source-only work)\npublication recorded',
     'fix(module): finish the change'),
])
def test_generated_description_preserves_prose(source, report, expected):
    _, ws, rec = source
    git(ws, 'commit', '--allow-empty', '-qm', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    assert checkpoint.final_metadata(rec, head, report)[1] == expected


def test_new_pr_omits_internal_report_lines(source):
    _, ws, rec = source
    git(ws, 'commit', '--allow-empty', '-qm', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    report = (SUMMARY + '\nSKIPPED: per-job Shuttle key check (source-only work)\n'
              'Internal gate: passed\n```entities-used\nnone\n```\npublication recorded')
    assert checkpoint.final_metadata(rec, head, report)[1] == SUMMARY


def test_a_body_marker_for_another_pr_does_not_keep_this_body(source, monkeypatch):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    checkpoint.record_body_set(rec, 8)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    checkpoint.finalize(rec, receipt, FEAT, SUMMARY, api=api)
    assert 'module.py' in writes[0][1]['body'] and SUMMARY not in writes[0][1]['body']


def test_a_new_pr_still_opens_with_the_summary_despite_a_body_marker(source):
    """The marker keeps an existing body; it never stands in for the body a new PR opens with."""
    _, ws, rec = source
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    checkpoint.record_body_set(rec, 7)
    assert checkpoint.final_metadata(rec, head, SUMMARY) == ('fix(module): finish the change', SUMMARY)
    # A later declaration keeps the marker, and the marker keeps the declaration.
    checkpoint.declare_metadata(rec, None, 'Declared body.')
    assert checkpoint.body_set_on(rec) == 7
    assert checkpoint.final_metadata(rec, head, SUMMARY)[1] == 'Declared body.'


def test_the_body_marker_is_refused_through_a_symlinked_directory(source, tmp_path):
    _, ws, rec = source
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (ws / '.work').symlink_to(elsewhere)
    with pytest.raises(eph.Refused, match='symlink'):
        checkpoint.record_body_set(rec, 7)
    assert checkpoint.body_set_on(rec) is None


# --- the second publish continues on the job's own draft (aegis-n27d.8.2 P3) ---

def _pending(ws, rec, *, pr=7, branch=None, head, job=None):
    import json
    path = ws / '.work' / 'publication-receipt.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'job': job or rec['name'], 'publication': dict(
        repo=rec['repo'], pr=pr, branch=branch or f"wt/{rec['name']}", head=head, verified=True)}))


def test_second_publish_continues_on_the_jobs_own_draft(source, monkeypatch):
    """8 jobs (3.0 h) re-entered PR creation for their second publish because the
    sandbox ledger did not yet show their own draft, and preflight refused."""
    from shantytown import task_publication
    _, ws, rec = source
    first = git(ws, 'rev-parse', 'HEAD')
    _pending(ws, rec, head=first)
    (ws / 'module.py').write_text('final\n')
    git(ws, 'commit', '-qam', 'fix(module): finish')
    final = git(ws, 'rev-parse', 'HEAD')
    seen = []
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('re-entered PR creation'))
    monkeypatch.setattr(task_publication, 'publish', lambda r, h, **k: seen.append(r) or dict(
        repo=r['repo'], pr=r['pr'], branch=r['publication_binding']['branch'], head=h, verified=True))
    got = checkpoint.publish(rec, final, api=lambda *a, **k: pytest.fail('forge'), verdict=None)
    assert got['pr'] == 7 and got['head'] == final
    assert seen[0]['publication_binding'] == dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=first)
    assert 'pr' not in rec                                   # the caller's record is not mutated


@pytest.mark.parametrize('fault', ['other-job', 'other-branch', 'no-receipt'])
def test_a_foreign_or_missing_receipt_is_never_adopted(source, monkeypatch, fault):
    from shantytown import task_publication
    _, ws, rec = source
    head = git(ws, 'rev-parse', 'HEAD')
    if fault == 'other-job':
        _pending(ws, rec, head=head, job='eph-task-ffffff')
    elif fault == 'other-branch':
        _pending(ws, rec, head=head, branch='feature/someone-else')
    monkeypatch.setattr(task_publication, 'publish', lambda *a, **k: pytest.fail('took the existing-PR path'))
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('opened a PR'))
    pushed = []
    monkeypatch.setattr(checkpoint, 'push_branch', lambda record, at, **k: pushed.append(at) or
                        {'repo': record['repo'], 'branch': f"wt/{record['name']}", 'head': at,
                         'verified': True, 'pr': None, 'branch_only': True})
    assert checkpoint.publish(rec, head, api=lambda *a, **k: {}, verdict=None)['pr'] is None
    assert pushed == [head]


def test_branch_checkpoint_pushes_only_the_scanned_commit(source, monkeypatch):
    """aegis-b3d9 review: a commit made during the scan never reaches the branch."""
    from shantytown import publication_text
    _, ws, rec = source
    remote = ws.parent / 'origin.git'
    git(ws, 'clone', '-q', '--bare', str(ws), str(remote))
    git(ws, 'remote', 'add', 'origin', str(remote))
    git(ws, 'fetch', '-q', 'origin')
    (ws / 'module.py').write_text('scanned\n')
    git(ws, 'commit', '-qam', 'fix(module): scanned change')
    scanned = git(ws, 'rev-parse', 'HEAD')
    monkeypatch.setattr(checkpoint.preflight, 'verify_origin', lambda *a: None)
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'check_push', lambda *a, **k: None)

    def scan_then_advance(read, base, head, **kwargs):
        assert head == scanned
        (ws / 'module.py').write_text('unscanned\n')
        git(ws, 'commit', '-qam', 'fix(module): made after the scan')
    monkeypatch.setattr(publication_text, 'commits', scan_then_advance)
    newer = None
    try:
        receipt = checkpoint.push_branch(rec, scanned, api=None)
    finally:
        newer = git(ws, 'rev-parse', 'HEAD')
    assert newer != scanned
    assert receipt['head'] == scanned
    pushed = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', f"refs/heads/wt/{rec['name']}"],
                            capture_output=True, text=True).stdout.strip()
    assert pushed == scanned
    contains = subprocess.run(['git', '--git-dir', str(remote), 'cat-file', '-e', newer],
                              capture_output=True)
    assert contains.returncode != 0


def test_stranded_push_refuses_an_expected_commit_it_cannot_resolve(source):
    _, ws, rec = source
    (ws / 'module.py').write_text('work\n')
    git(ws, 'commit', '-qam', 'fix(module): work')
    note = eph.push_stranded_work(rec, base='main', expected='f' * 40)
    assert 'NOT pushed' in note and not rec.get('publication')


def test_branch_checkpoint_needs_this_attempts_own_push(source, monkeypatch):
    """A preloaded same-head receipt is not this attempt's push (aegis-b3d9 review)."""
    from shantytown import publication_text
    _, ws, rec = source
    head = git(ws, 'rev-parse', 'HEAD')
    prior = {'branch': f"wt/{rec['name']}", 'head': head, 'verified': True}
    rec['publication'] = dict(prior)
    monkeypatch.setattr(checkpoint.preflight, 'verify_origin', lambda *a: None)
    monkeypatch.setattr(checkpoint.preflight, 'git', lambda ws_, *args: head if args[0] == 'rev-parse' else '')
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'commits', lambda *a, **k: None)
    monkeypatch.setattr(eph, 'push_stranded_work',
                        lambda *a, **k: 'branch NOT pushed: worktree is not on the job branch')
    with pytest.raises(eph.Refused, match='NOT pushed'):
        checkpoint.push_branch(rec, head, api=None)
    assert rec['publication'] == prior


def _github_origin(ws, repo, monkeypatch, *, claimed=None):
    """origin is a local bare clone, but origin's URL reads as GitHub's URL for
    `claimed` (default: the bound repo), so origin identity checks run for real."""
    remote = ws.parent / 'origin.git'
    git(ws, 'clone', '-q', '--bare', str(ws), str(remote))
    git(ws, 'remote', 'add', 'origin', str(remote))
    real = checkpoint.preflight.git
    url = f'https://github.com/{claimed or repo}.git'
    monkeypatch.setattr(checkpoint.preflight, 'git',
                        lambda tree, *args: url if args == ('remote', 'get-url', 'origin') else real(tree, *args))
    return remote


def test_refused_ending_names_the_focused_push_and_respawn_resumes_it(source, monkeypatch):
    """Focused validation pushed A; the ending's checkpoint is refused. The
    comment and a respawn still name A, newer work stays unpublished, no PR."""
    from shantytown import publication_receipt
    root, ws, rec = source
    remote = _github_origin(ws, rec['repo'], monkeypatch)
    (ws / 'module.py').write_text('focused\n')
    git(ws, 'commit', '-qam', 'fix(module): focused change')
    a = git(ws, 'rev-parse', 'HEAD')
    git(ws, 'push', '-q', 'origin', f"{a}:refs/heads/wt/{rec['name']}")
    receipt = {'repo': rec['repo'], 'pr': None, 'branch': f"wt/{rec['name']}", 'head': a,
               'verified': True, 'branch_only': True}
    publication_receipt.submit(root, rec['name'], receipt, ws)
    assert 'branch checkpoint recorded' in publication_receipt.merge(root, rec['name'])
    # Newer work plus an uncommitted instruction change: the ending refuses its commit.
    (ws / 'module.py').write_text('newer\n')
    (ws / 'AGENTS.md').write_text('# changed\n')
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('opened a PR'))
    current = eph.read(root, rec['name'])
    note = checkpoint.preserve(root, current, api=lambda *a, **k: pytest.fail('PR API'), verdict='blocked')
    assert note.startswith('end publication: unpublished')
    assert f"last pushed checkpoint wt/{rec['name']} at {a}" in note
    remote_head = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', f"refs/heads/wt/{rec['name']}"],
                                 capture_output=True, text=True).stdout.strip()
    assert remote_head == a
    ended = eph.read(root, rec['name'])
    ended['result'] = {'verdict': 'blocked'}
    from shantytown import job_evidence
    assert f"Checkpoint: wt/{rec['name']}. SHA: {a}." in job_evidence.summary(ended, 'run-1')
    eph.write(root, ended)
    new = {**ended, 'name': 'eph-task-def456', 'publication': None, 'result': None,
           'branch_checkpoint': None, 'end_publication': None}
    checkpoint.resume(root, new)
    assert new['resume_branch'] == {'branch': f"wt/{rec['name']}", 'head': a} and not new.get('pr')


def test_branch_receipt_from_an_unrelated_origin_is_refused(source, monkeypatch):
    """Same branch and head on a remote that is not the bound repository."""
    from shantytown import publication_receipt
    root, ws, rec = source
    remote = _github_origin(ws, rec['repo'], monkeypatch, claimed='other/repo')
    (ws / 'module.py').write_text('focused\n')
    git(ws, 'commit', '-qam', 'fix(module): focused change')
    a = git(ws, 'rev-parse', 'HEAD')
    git(ws, 'push', '-q', 'origin', f"{a}:refs/heads/wt/{rec['name']}")
    publication_receipt.submit(root, rec['name'], {
        'repo': rec['repo'], 'pr': None, 'branch': f"wt/{rec['name']}", 'head': a,
        'verified': True, 'branch_only': True}, ws)
    with pytest.raises(eph.Refused, match='origin differs'):
        publication_receipt.merge(root, rec['name'], api=lambda *a, **k: pytest.fail('forge'))
    assert not eph.read(root, rec['name']).get('branch_checkpoint')


@pytest.mark.parametrize('head', [7, None, ['a' * 40], 'A' * 40])
def test_malformed_branch_receipts_are_refused_not_crashed(source, head):
    import json
    from shantytown import publication_receipt, task_publication
    root, ws, rec = source
    receipt = {'repo': rec['repo'], 'pr': None, 'branch': f"wt/{rec['name']}", 'head': head,
               'verified': True, 'branch_only': True}
    with pytest.raises(eph.Refused):
        publication_receipt.submit(root, rec['name'], receipt, ws)
    # A file written past submit (by the job itself) is still refused, not a TypeError.
    (ws / '.work').mkdir(exist_ok=True)
    (ws / publication_receipt.FILE).write_text(json.dumps(
        {'version': 1, 'job': rec['name'], 'publication': receipt}))
    with pytest.raises(eph.Refused):
        publication_receipt.merge(root, rec['name'], api=lambda *a, **k: pytest.fail('forge'))
    pr_receipt = {**receipt, 'pr': 7, 'branch_only': False}
    (ws / publication_receipt.FILE).write_text(json.dumps(
        {'version': 1, 'job': rec['name'], 'publication': pr_receipt}))
    assert task_publication.pending_receipt(rec, ws) is None


def test_failed_pr_write_after_the_done_push_names_the_new_head(source, monkeypatch):
    """Focused A recorded; DONE pushes B, then PR creation fails. The ending and
    a respawn name B, the branch's actual head."""
    root, ws, rec = source
    remote = _github_origin(ws, rec['repo'], monkeypatch)
    (ws / 'module.py').write_text('focused\n')
    git(ws, 'commit', '-qam', 'fix(module): focused change')
    a = git(ws, 'rev-parse', 'HEAD')
    current = eph.read(root, rec['name'])
    current['branch_checkpoint'] = {'repo': rec['repo'], 'branch': f"wt/{rec['name']}", 'head': a}
    eph.write(root, current)
    (ws / 'module.py').write_text('final\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    b = git(ws, 'rev-parse', 'HEAD')
    from shantytown import publication_text
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'commits', lambda *a, **k: None)
    monkeypatch.setattr(publication_text, 'check_push', lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, '_sanitize', lambda api, repo, forge, pairs, **kw: (dict(pairs), None, []))

    def refuse(*a, **k):
        raise checkpoint.preflight.Refused('PR create refused')
    monkeypatch.setattr(checkpoint.preflight, 'run', refuse)
    note = checkpoint.preserve(root, current, api=lambda *a, **k: {}, verdict='done',
                               summary='Finished the module change.')
    branch_head = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', f"refs/heads/wt/{rec['name']}"],
                                 capture_output=True, text=True).stdout.strip()
    # The ending's snapshot may add a commit on B; the branch holds that head.
    assert subprocess.run(['git', '-C', str(ws), 'merge-base', '--is-ancestor', b, branch_head]).returncode == 0
    b = branch_head
    assert note.startswith('end publication: unpublished')
    assert f"last pushed checkpoint wt/{rec['name']} at {b}" in note and a not in note
    assert 'PR state UNKNOWN' in note
    ended = eph.read(root, rec['name'])
    ended['result'] = {'verdict': 'blocked'}
    eph.write(root, ended)
    new = {**ended, 'name': 'eph-task-def456', 'publication': None, 'result': None,
           'branch_checkpoint': None, 'end_publication': None}
    checkpoint.resume(root, new)
    assert new['resume_branch'] == {'branch': f"wt/{rec['name']}", 'head': b, 'pr': 'unknown'}


def test_candidate_refusal_before_any_create_keeps_both_reads_and_no_pr(source, monkeypatch):
    """The preflight refused before sending a create: the ending records both
    candidate reads and leaves the PR absent, not UNKNOWN."""
    root, ws, rec = source
    _github_origin(ws, rec['repo'], monkeypatch)
    from shantytown import publication_text
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'commits', lambda *a, **k: None)
    monkeypatch.setattr(publication_text, 'check_push', lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, '_sanitize', lambda api, repo, forge, pairs, **kw: (dict(pairs), None, []))
    (ws / 'module.py').write_text('final\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    first = {'head': 'a' * 40, 'head_ref': f"wt/{rec['name']}", 'base': 'b' * 40,
             'base_ref': 'main', 'files': ['module.py']}
    final = {**first, 'head': 'c' * 40}

    def refuse(*a, **k):
        raise checkpoint.preflight.CandidateChanged(first, final)
    # The real run() wrapper marks the refusal as sent before any create.
    monkeypatch.setattr(checkpoint.preflight, '_run', refuse)
    note = checkpoint.preserve(root, eph.read(root, rec['name']), api=lambda *a, **k: {},
                               verdict='done', summary='Finished the module change.')
    ended = eph.read(root, rec['name'])
    assert note.startswith('end publication: unpublished') and 'PR state UNKNOWN' not in note
    assert ended['end_publication']['candidates'] == {'first': first, 'final': final}
    assert ended['branch_checkpoint'].get('pr') is None


@pytest.mark.parametrize('bound,url', [
    ('github', 'https://forge.example/owner/repo.git'),
    ('forgejo', 'https://github.com/owner/repo.git'),
])
def test_branch_receipt_on_another_forge_is_refused_with_the_default_api(source, monkeypatch, bound, url):
    """Same repo path, branch and head on a different forge: the job's binding,
    not origin, chooses the forge, so nothing is recorded."""
    from shantytown import publication_receipt
    root, ws, rec = source
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    monkeypatch.delenv('SHANTY_FORGE_HOST_ALIASES', raising=False)
    current = eph.read(root, rec['name'])
    current['forge'] = bound
    eph.write(root, current)
    remote = ws.parent / 'origin.git'
    git(ws, 'clone', '-q', '--bare', str(ws), str(remote))
    git(ws, 'remote', 'add', 'origin', str(remote))
    real = checkpoint.preflight.git
    monkeypatch.setattr(checkpoint.preflight, 'git',
                        lambda tree, *args: url if args == ('remote', 'get-url', 'origin') else real(tree, *args))
    (ws / 'module.py').write_text('focused\n')
    git(ws, 'commit', '-qam', 'fix(module): focused change')
    a = git(ws, 'rev-parse', 'HEAD')
    git(ws, 'push', '-q', 'origin', f"{a}:refs/heads/wt/{rec['name']}")
    publication_receipt.submit(root, rec['name'], {
        'repo': rec['repo'], 'pr': None, 'branch': f"wt/{rec['name']}", 'head': a,
        'verified': True, 'branch_only': True}, ws)
    with pytest.raises(eph.Refused, match='origin'):
        publication_receipt.merge(root, rec['name'])
    assert not eph.read(root, rec['name']).get('branch_checkpoint')


def test_lost_create_reply_is_unknown_and_a_respawn_never_opens_a_second_pr(source, monkeypatch):
    """The forge creates the DONE PR but the reply is lost. The ending must not
    claim no PR exists, and across both jobs exactly one create happens."""
    root, ws, rec = source
    remote = _github_origin(ws, rec['repo'], monkeypatch)
    from shantytown import publication_text
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'commits', lambda *a, **k: None)
    monkeypatch.setattr(publication_text, 'check_push', lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, '_sanitize', lambda api, repo, forge, pairs, **kw: (dict(pairs), None, []))
    forge = {}          # head branch -> PR number, the server's real state
    creates = []

    def create(ws_, repo, base, item, body, title, decisions, **kwargs):
        branch = checkpoint.preflight.git(ws_, 'symbolic-ref', '--short', 'HEAD')
        if branch in forge:
            raise checkpoint.preflight.Refused('candidate branch already has an open PR')
        creates.append(branch)
        forge[branch] = 40 + len(creates)
        raise OSError('connection reset after the server created the PR')
    monkeypatch.setattr(checkpoint.preflight, 'run', create)
    monkeypatch.setattr(checkpoint.preflight, 'candidate_prs',
                        lambda api, repo, branch: [forge[branch]] if branch in forge else [])
    (ws / 'module.py').write_text('final\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    first = eph.read(root, rec['name'])
    note = checkpoint.preserve(root, first, api=lambda *a, **k: {}, verdict='done',
                               summary='Finished the module change.')
    assert 'no PR until done' not in note and 'PR state UNKNOWN' in note
    ended = eph.read(root, rec['name'])
    assert ended['branch_checkpoint']['pr'] == 'unknown'
    ended['result'] = {'verdict': 'blocked'}
    eph.write(root, ended)
    # The respawn resumes that branch on its own job branch and reports done.
    name = 'eph-task-def456'
    git(ws, 'checkout', '-qb', f'wt/{name}')
    new = {**ended, 'name': name, 'publication': None, 'result': None, 'pr': None,
           'branch_checkpoint': None, 'end_publication': None, 'spawned_at': 2}
    checkpoint.resume(root, new)
    assert new['resume_branch']['pr'] == 'unknown' and not new.get('pr')
    eph.write(root, new)
    (ws / 'module.py').write_text('final again\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change again')
    second = eph.read(root, name)
    note2 = checkpoint.preserve(root, second, api=lambda *a, **k: {}, verdict='done',
                                summary='Finished the module change.')
    first_branch = f"wt/{rec['name']}"
    assert f"already has PR #{forge[first_branch]}" in note2
    assert creates == [f"wt/{rec['name']}"]


@pytest.mark.parametrize('readback', ['timeout', 'binding'])
def test_created_pr_with_failed_read_back_is_unverified_and_reconciled_once(source, monkeypatch, readback):
    """The create returns #N, then the pulls/N read-back times out or its binding
    does not match. The ending keeps #N as UNVERIFIED and never claims that no
    PR exists; a respawn reconciles #N; exactly one create across both jobs."""
    root, ws, rec = source
    _github_origin(ws, rec['repo'], monkeypatch)
    from shantytown import publication_text
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'commits', lambda *a, **k: None)
    monkeypatch.setattr(publication_text, 'check_push', lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, '_sanitize', lambda api, repo, forge, pairs, **kw: (dict(pairs), None, []))
    forge = {}          # head branch -> PR number, the server's real state
    creates = []

    def create(ws_, repo, base, item, body, title, decisions, **kwargs):
        branch = checkpoint.preflight.git(ws_, 'symbolic-ref', '--short', 'HEAD')
        if branch in forge:
            raise checkpoint.preflight.Refused('candidate branch already has an open PR')
        creates.append(branch)
        forge[branch] = 40 + len(creates)
        return {'number': forge[branch], 'created': f'https://github.com/{repo}/pull/{forge[branch]}'}
    monkeypatch.setattr(checkpoint.preflight, 'run', create)
    monkeypatch.setattr(checkpoint.preflight, 'candidate_prs',
                        lambda api, repo, branch: [forge[branch]] if branch in forge else [])

    def api(path, *a, **k):
        if path.startswith(f"repos/{rec['repo']}/pulls/") and readback == 'timeout':
            raise TimeoutError('read-back timed out after the create')
        return {}
    if readback == 'binding':
        from shantytown import task_publication
        monkeypatch.setattr(task_publication, 'pr_binding',
                            lambda repo, number, info, forge='github': {
                                'repo': repo, 'pr': number, 'branch': 'wt/someone-else', 'head': '0' * 40})
    (ws / 'module.py').write_text('final\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    first = eph.read(root, rec['name'])
    note = checkpoint.preserve(root, first, api=api, verdict='done',
                               summary='Finished the module change.')
    number = forge[f"wt/{rec['name']}"]
    assert 'no PR until done' not in note
    assert f'PR #{number}' in note and 'UNVERIFIED' in note
    ended = eph.read(root, rec['name'])
    assert ended['branch_checkpoint']['pr'] == f'unverified:#{number}'
    assert not ended.get('pr')
    ended['result'] = {'verdict': 'blocked'}
    eph.write(root, ended)
    # The respawn resumes that branch on its own job branch and reports done.
    name = 'eph-task-def456'
    git(ws, 'checkout', '-qb', f'wt/{name}')
    new = {**ended, 'name': name, 'publication': None, 'result': None, 'pr': None,
           'branch_checkpoint': None, 'end_publication': None, 'spawned_at': 2}
    checkpoint.resume(root, new)
    assert new['resume_branch']['pr'] == f'unverified:#{number}' and not new.get('pr')
    eph.write(root, new)
    (ws / 'module.py').write_text('final again\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change again')
    second = eph.read(root, name)
    note2 = checkpoint.preserve(root, second, api=api, verdict='done',
                                summary='Finished the module change.')
    assert f'already has PR #{number}' in note2
    assert creates == [f"wt/{rec['name']}"]


def test_unverified_pr_absent_from_the_branch_listing_is_read_directly(source, monkeypatch):
    """A listing that does not show #N is not proof of absence: #N itself is read."""
    _, ws, rec = source
    rec['resume_branch'] = {'branch': 'wt/eph-task-old', 'head': 'a' * 40, 'pr': 'unverified:#41'}
    monkeypatch.setattr(checkpoint.preflight, 'candidate_prs', lambda *a: [])
    reads = []

    def unreadable(path, *a, **k):
        reads.append(path)
        raise TimeoutError('forge unavailable')
    with pytest.raises(eph.Refused, match='PR #41 UNVERIFIED and unreadable'):
        checkpoint.reconcile_resumed_pr(rec, api=unreadable)
    assert reads == ['repos/owner/repo/pulls/41']
    for answer in ({'state': 'open'}, {}, None):
        with pytest.raises(eph.Refused, match='already has PR #41'):
            checkpoint.reconcile_resumed_pr(rec, api=lambda *a, **k: answer)
    assert checkpoint.reconcile_resumed_pr(rec, api=lambda *a, **k: {'state': 'closed'}) is None


@pytest.mark.parametrize('mark,number', [('unverified:#41', 41), ('unverified:#0', None),
                                         ('unverified:#041', None), ('unverified:#41x', None),
                                         ('unknown', None), (41, None), (None, None)])
def test_unverified_mark_parsing_is_exact(mark, number):
    assert checkpoint.unverified_number(mark) == number
    assert checkpoint.pending_pr(mark) is (number is not None or mark == 'unknown')


def test_unreadable_resumed_branch_pr_state_refuses_creation(source, monkeypatch):
    _, ws, rec = source
    rec['resume_branch'] = {'branch': 'wt/eph-task-old', 'head': 'a' * 40, 'pr': 'unknown'}

    def unreadable(*a, **k):
        raise OSError('forge unavailable')
    monkeypatch.setattr(checkpoint.preflight, 'candidate_prs', unreadable)
    with pytest.raises(eph.Refused, match='PR state UNKNOWN'):
        checkpoint.reconcile_resumed_pr(rec, api=None)
    monkeypatch.setattr(checkpoint.preflight, 'candidate_prs', lambda *a: [])
    assert checkpoint.reconcile_resumed_pr(rec, api=None) is None


@pytest.mark.parametrize('number_returned', [False, True])
def test_multi_hop_resume_reconciles_every_earlier_branch(source, monkeypatch, number_returned):
    """A creates #41 but cannot verify it; B resumes A and ends
    blocked on its own branch; C resumes B. C must still find #41 on A's
    branch, so exactly one PR is ever created across the chain."""
    root, ws, rec = source
    _github_origin(ws, rec['repo'], monkeypatch)
    from shantytown import publication_text
    monkeypatch.setattr(publication_text, 'public_target', lambda *a, **k: True)
    monkeypatch.setattr(publication_text, 'item_checker', lambda: (lambda item: True))
    monkeypatch.setattr(publication_text, 'commits', lambda *a, **k: None)
    monkeypatch.setattr(publication_text, 'check_push', lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, '_sanitize', lambda api, repo, forge, pairs, **kw: (dict(pairs), None, []))
    forge, creates = {}, []

    def create(ws_, repo, base, item, body, title, decisions, **kwargs):
        branch = checkpoint.preflight.git(ws_, 'symbolic-ref', '--short', 'HEAD')
        if branch in forge:
            raise checkpoint.preflight.Refused('candidate branch already has an open PR')
        creates.append(branch)
        forge[branch] = 40 + len(creates)
        if number_returned:
            return {'number': forge[branch], 'created': f'https://github.com/{repo}/pull/{forge[branch]}'}
        raise OSError('connection reset after the server created the PR')
    monkeypatch.setattr(checkpoint.preflight, 'run', create)
    monkeypatch.setattr(checkpoint.preflight, 'candidate_prs',
                        lambda api, repo, branch: [forge[branch]] if branch in forge and not number_returned else [])

    def job(name, spawned_at, verdict, prior):
        git(ws, 'checkout', '-qb', f'wt/{name}')
        new = {**prior, 'name': name, 'publication': None, 'result': None, 'pr': None,
               'branch_checkpoint': None, 'end_publication': None, 'resume_branch': None,
               'spawned_at': spawned_at}
        checkpoint.resume(root, new)
        eph.write(root, new)
        (ws / 'module.py').write_text(f'{name}\n')
        git(ws, 'commit', '-qam', 'fix(module): continue the change')
        note = checkpoint.preserve(root, eph.read(root, name), api=lambda *a, **k: {},
                                   verdict=verdict, summary='Finished the module change.')
        ended = eph.read(root, name)
        ended['result'] = {'verdict': 'blocked'}
        eph.write(root, ended)
        return note, ended

    (ws / 'module.py').write_text('a\n')
    git(ws, 'commit', '-qam', 'fix(module): start the change')
    checkpoint.preserve(root, eph.read(root, rec['name']), api=lambda *a, **k: {},
                        verdict='done', summary='Finished the module change.')
    a = eph.read(root, rec['name'])
    a['result'] = {'verdict': 'blocked'}
    eph.write(root, a)
    first_branch = f"wt/{rec['name']}"
    assert forge == {first_branch: 41}
    _, b = job('eph-task-bbb111', 2, 'blocked', a)
    assert b['resume_branch']['branch'] == first_branch and b['branch_checkpoint']
    note, c = job('eph-task-ccc222', 3, 'done', b)
    assert c['resume_branch']['branch'] == 'wt/eph-task-bbb111'
    mark = 'unverified:#41' if number_returned else 'unknown'
    assert c['resume_branch']['lineage'] == [{'branch': first_branch, 'pr': mark}]
    assert 'already has PR #41' in note
    assert creates == [first_branch]


def test_malformed_or_overlong_resume_lineage_refuses(source):
    _, _, rec = source
    for lineage in ({}, [{'branch': 'wt/old', 'pr': 'invalid'}],
                    ['not-a-job-branch'], 'wt/x', [f'wt/eph-task-{i}' for i in range(17)]):
        rec['resume_branch'] = {'branch': 'wt/eph-task-old', 'head': 'a' * 40, 'lineage': lineage}
        with pytest.raises(eph.Refused, match='lineage'):
            checkpoint.reconcile_resumed_pr(rec, api=None)


def _pr_bound_job(source, monkeypatch):
    """A job bound to an existing PR whose branch lives on a real bare remote.

    The stand-in for the PR push really moves the remote branch, so a stop
    that still published would change the head these tests compare."""
    from shantytown import task_publication
    root, ws, rec = source
    remote = ws.parent / 'origin.git'
    git(ws.parent, 'init', '-q', '--bare', str(remote))
    git(ws, 'remote', 'add', 'origin', str(remote))
    pr_branch = 'feature/approved'
    git(ws, 'push', '-q', 'origin', f'HEAD:refs/heads/{pr_branch}')
    approved = git(ws, 'rev-parse', 'HEAD')
    rec.update(pr=7, publication_binding=dict(repo=rec['repo'], pr=7, branch=pr_branch, head=approved))
    eph.write(root, rec)
    pushes = []

    def push(record, head, **kwargs):
        pushes.append(head)
        git(ws, 'push', '-q', 'origin', f'{head}:refs/heads/{pr_branch}')
        return dict(repo=record['repo'], pr=7, branch=pr_branch, head=head, verified=True)
    monkeypatch.setattr(task_publication, 'publish', push)
    monkeypatch.setattr(checkpoint, 'push_branch', lambda *a, **k: pytest.fail('pushed a branch'))

    def remote_head():
        return git(ws, 'ls-remote', 'origin', f'refs/heads/{pr_branch}').split()[0]
    return root, ws, rec, approved, pushes, remote_head


def _stop(root, rec, monkeypatch):
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    monkeypatch.setattr(eph, 'notify', lambda *a, **k: [])
    eph.finish(root, rec['name'], 'failed', 'stopped by operator', 'stopped',
               persist_event=lambda *a: None, comment=lambda *a: None,
               schedule_teardown=lambda name: None, now=2)
    return eph.read(root, rec['name'])


def test_stop_on_a_pr_bound_job_keeps_edits_local_and_the_pr_head_unchanged(source, monkeypatch):
    root, ws, rec, approved, pushes, remote_head = _pr_bound_job(source, monkeypatch)
    (ws / 'module.py').write_text('unfinished\n')
    saved = _stop(root, rec, monkeypatch)
    assert remote_head() == approved and pushes == []
    head = git(ws, 'rev-parse', 'HEAD')
    assert head != approved and git(ws, 'show', 'HEAD:module.py') == 'unfinished'
    assert saved['end_publication'] == {'state': 'local', 'head': head, 'branch': f"wt/{rec['name']}",
                                        'pr': 7, 'workspace': str(ws)}
    assert f"PR #7 head unchanged" in saved['result']['summary']


def test_stop_on_a_pr_bound_job_without_edits_pushes_nothing(source, monkeypatch):
    root, ws, rec, approved, pushes, remote_head = _pr_bound_job(source, monkeypatch)
    saved = _stop(root, rec, monkeypatch)
    assert remote_head() == approved and pushes == []
    assert git(ws, 'rev-parse', 'HEAD') == approved
    assert saved['end_publication']['state'] == 'local'


def test_pr_bound_job_with_only_a_pending_receipt_is_kept_local(source, monkeypatch):
    from shantytown import task_publication
    root, ws, rec, approved, pushes, remote_head = _pr_bound_job(source, monkeypatch)
    for key in ('pr', 'publication_binding'):
        rec.pop(key)
    monkeypatch.setattr(task_publication, 'adopt_pending_pr', lambda r: {**r, 'pr': 9})
    (ws / 'module.py').write_text('unfinished\n')
    note = checkpoint.preserve(root, rec, api=lambda *a, **k: pytest.fail('forge'), verdict='blocked')
    assert remote_head() == approved and pushes == [] and 'PR #9 head unchanged' in note


def test_done_on_a_pr_bound_job_still_publishes_to_its_pr(source, monkeypatch):
    root, ws, rec, approved, pushes, remote_head = _pr_bound_job(source, monkeypatch)
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    monkeypatch.setattr(checkpoint, 'finalize', lambda rec, receipt, *a, **k: {**receipt, 'final': True})
    note = checkpoint.preserve(root, rec, api=lambda *a, **k: {}, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published', note
    assert pushes == [head] and remote_head() == head


def test_local_ending_summary_does_not_name_the_unpushed_head_as_the_prs():
    from shantytown import job_evidence
    rec = dict(job='task', repo='owner/repo', result={'verdict': 'failed', 'cause': 'stopped'},
               end_publication={'state': 'local', 'head': 'b' * 40, 'branch': 'wt/job', 'pr': 7,
                                'workspace': '/tmp/ws'})
    text = job_evidence.summary(rec, 'ev-1')
    assert 'PR: owner/repo#7.' in text and 'SHA: ' not in text
    assert f"Unpushed work kept locally: wt/job at {'b' * 40}." in text


# --- a PR title describes the whole PR, not its newest commit ---
# A feat PR was renamed fix -> refactor -> test by successive jobs, and a perf
# PR was created and released as "style: satisfy clippy" from its last commit.

FEAT = 'feat(module): measure the phases'


def test_pr_title_takes_the_most_significant_commit_not_the_newest():
    newest_first = ['style(module): satisfy the linter', 'test(module): cover it',
                    FEAT, 'fix(module): mark the handler', 'wip(task): preserve unfinished source changes']
    assert checkpoint.pr_title(newest_first) == FEAT
    assert checkpoint.pr_title(['refactor(a): newer', 'perf(a): older']) == 'perf(a): older'
    assert checkpoint.pr_title(['test(a): newer', 'fix(a): middle', 'fix(a): older']) == 'fix(a): middle'
    assert checkpoint.pr_title(['fix(a): newer', 'feat(a)!: drop the old flag', 'feat(a): newest feat']) \
        == 'feat(a)!: drop the old flag'
    assert checkpoint.pr_title(['wip(task): preserve unfinished source changes']) == ''


def test_done_creation_with_mixed_commits_titles_the_most_significant_type(source):
    _, ws, rec = source
    for subject in ('fix(module): mark the handler', FEAT, 'refactor(module): extract it',
                    'style(module): satisfy the linter'):
        (ws / 'module.py').write_text(subject + '\n')
        git(ws, 'commit', '-qam', subject)
    head = git(ws, 'rev-parse', 'HEAD')
    assert checkpoint.final_metadata(rec, head, SUMMARY)[0] == FEAT


@pytest.mark.parametrize('current, proposed, scope_change, kept', [
    (FEAT, 'test(module): cover it', False, FEAT),
    (FEAT, 'test(module): cover it', True, FEAT),        # never a less significant subject
    (FEAT, 'feat(module): rescope it', False, FEAT),     # equal, but no declared scope change
    (FEAT, 'feat(module): rescope it', True, 'feat(module): rescope it'),
    ('fix(module): narrow', FEAT, True, FEAT),
    (checkpoint.WIP_TITLE, 'test(module): cover it', False, 'test(module): cover it'),
    ('WIP: ' + checkpoint.WIP_TITLE, 'fix(a): b', False, 'fix(a): b'),
    ('WIP: ' + FEAT, 'test(module): cover it', False, FEAT),
    ('Some hand title', 'fix(a): b', False, 'fix(a): b'),
])
def test_kept_title_rule(current, proposed, scope_change, kept):
    assert checkpoint.kept_title(current, proposed, scope_change=scope_change) == kept


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_follow_on_done_publication_leaves_a_feat_title_unchanged(source, monkeypatch, forge):
    """The fixture's follow-on job commits a fix; the PR it resumes already says feat."""
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge, draft=False, title=FEAT)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published', note
    assert 'module.py' in writes[0][1]['body'] and SUMMARY not in writes[0][1]['body']
    assert api(f"repos/{rec['repo']}/pulls/7")['title'] == FEAT


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_publication_never_undrafts_a_parked_draft(source, monkeypatch, forge):
    """Two parked Forgejo drafts lost their WIP: prefix to a job's publication
    and became landable while their change was still gated on a watch."""
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge, title=FEAT)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published; PR kept as a draft (parked before this job)', note
    assert [set(w[1]) for w in writes] == [{'body'}]
    assert 'module.py' in writes[0][1]['body'] and SUMMARY not in writes[0][1]['body']
    pull = api(f"repos/{rec['repo']}/pulls/7")
    assert pull['draft'] is True
    assert pull['title'] == ('WIP: ' if forge == FORGEJO else '') + FEAT
    assert eph.read(root, rec['name'])['end_publication']['draft_kept'] is True


@pytest.mark.parametrize('scope_change', [False, True])
@pytest.mark.parametrize('prefix', ['WIP: ', '[WIP] ', 'wip: '])
def test_republish_to_a_forgejo_wip_pr_keeps_it_a_draft(source, monkeypatch, scope_change, prefix):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'forgejo', title=FEAT)
    api(f"repos/{rec['repo']}/pulls/7", {'title': prefix + FEAT}, method='PATCH')
    writes.clear()
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    # The same title the PR already carries under its prefix: this used to be
    # written back bare, which is exactly the un-draft.
    got = checkpoint.update_metadata(rec, receipt, FEAT, BODY, api=api, scope_change=scope_change)
    assert got['metadata'] == ['body'] and all('title' not in w[1] for w in writes)
    # A declared scope change still retitles, under the same prefix.
    got = checkpoint.update_metadata(rec, receipt, 'feat(module): rescope it', None, api=api,
                                     scope_change=True)
    want = prefix.strip() + ' feat(module): rescope it'
    assert writes[-1] == ('patch', {'title': want}) and got['metadata'] == ['title']
    pull = api(f"repos/{rec['repo']}/pulls/7")
    assert pull['title'] == want


def test_metadata_update_refuses_when_the_forge_drops_the_draft(source, monkeypatch):
    """The read-back check must be able to say no: a forge that un-drafts on
    edit is reported, not recorded as a clean publication."""
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', title=FEAT,
                                                readback={'draft': False})
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    with pytest.raises(eph.Refused, match='draft state lost'):
        checkpoint.update_metadata(rec, receipt, FEAT, BODY, api=api)


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_done_publication_refuses_when_a_parked_draft_is_undrafted(source, monkeypatch, forge):
    """On Forgejo the read-back keeps the WIP: title yet says draft=false; the
    title must not outvote the forge's own answer."""
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, forge, title=FEAT,
                                                readback={'draft': False})
    with pytest.raises(eph.Refused, match='read-back UNKNOWN'):
        checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    if forge == FORGEJO:
        assert api(f"repos/{rec['repo']}/pulls/7")['title'] == 'WIP: ' + FEAT


def test_forgejo_metadata_update_refuses_an_explicit_draft_false(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'forgejo', title=FEAT,
                                                readback={'draft': False})
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    with pytest.raises(eph.Refused, match='draft state lost'):
        checkpoint.update_metadata(rec, receipt, FEAT, BODY, api=api)
    assert api(f"repos/{rec['repo']}/pulls/7")['title'] == 'WIP: ' + FEAT


CUSTOM = dict(marker='Draft: ', markers=('draft:',))


def test_forgejo_metadata_update_keeps_a_custom_draft_marker(source, monkeypatch):
    """A marker publication cannot reproduce used to be PATCHed away before the
    read-back, un-drafting the PR; no title write may happen at all."""
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'forgejo', title=FEAT, **CUSTOM)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    got = checkpoint.update_metadata(rec, receipt, 'feat(module): rescope it', BODY, api=api,
                                     scope_change=True)
    assert got['metadata'] == ['body'] and 'draft marker' in got['title_kept']
    assert writes and all('title' not in w[1] for w in writes)
    pull = api(f"repos/{rec['repo']}/pulls/7")
    assert pull['title'] == 'Draft: ' + FEAT and pull['draft'] is True


def test_forgejo_done_publication_keeps_a_custom_draft_marker(source, monkeypatch):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'forgejo', title=FEAT, **CUSTOM)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    eph.write(root, rec)
    note = checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY)
    assert note == 'end publication: published; PR kept as a draft (parked before this job)', note
    assert 'module.py' in writes[0][1]['body'] and SUMMARY not in writes[0][1]['body']
    pull = api(f"repos/{rec['repo']}/pulls/7")
    assert pull['title'] == 'Draft: ' + FEAT and pull['draft'] is True


@pytest.mark.parametrize('scope_change', [False, True])
def test_follow_on_metadata_update_does_not_rename_to_a_test_commit(source, monkeypatch, scope_change):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    got = checkpoint.update_metadata(rec, receipt, 'test(module): cover it', BODY, api=api,
                                     scope_change=scope_change)
    assert [set(w[1]) for w in writes] == [{'body'}]
    assert 'title_kept' in got and got['metadata'] == ['body']
    assert api(f"repos/{rec['repo']}/pulls/7")['title'] == FEAT


def test_declared_scope_change_may_retitle_with_an_equal_type(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    got = checkpoint.update_metadata(rec, receipt, 'feat(module): rescope it', None, api=api,
                                     scope_change=True)
    assert writes == [('patch', {'title': 'feat(module): rescope it'})] and 'title_kept' not in got
    # Undeclared, the same title is kept: the rule can say no.
    writes.clear()
    got = checkpoint.update_metadata(rec, receipt, FEAT.replace('measure', 'time'), None, api=api)
    assert writes == [] and 'title_kept' in got


def _fix_then_push(source, monkeypatch, later):
    """Focused fix A is pushed and its receipt submitted; the job then commits
    `later` and pushes that head B to its own branch."""
    from shantytown import publication_receipt
    root, ws, rec = source
    remote = _github_origin(ws, rec['repo'], monkeypatch)
    (ws / 'module.py').write_text('fixed\n')
    git(ws, 'commit', '-qam', 'fix(module): tested change')
    a = git(ws, 'rev-parse', 'HEAD')
    git(ws, 'push', '-q', 'origin', f"{a}:refs/heads/wt/{rec['name']}")
    publication_receipt.submit(root, rec['name'], {
        'repo': rec['repo'], 'pr': None, 'branch': f"wt/{rec['name']}", 'head': a,
        'verified': True, 'branch_only': True}, ws)
    (ws / later).write_text('later\n')
    git(ws, 'add', later)
    git(ws, 'commit', '-qm', 'docs: note the change')
    b = git(ws, 'rev-parse', 'HEAD')
    git(ws, 'push', '-q', 'origin', f"{b}:refs/heads/wt/{rec['name']}")
    return root, ws, rec, remote, a, b


@pytest.mark.parametrize('later,docs_only', [('NOTES.md', True), ('extra.py', False)])
def test_receipt_binds_the_pushed_remote_head_and_states_the_delta(source, monkeypatch, later, docs_only):
    """A docs push after the tested fix: the ending binds the remote head, never
    the cached tested one, and records tested vs published and the delta kind."""
    from shantytown import publication_receipt
    root, ws, rec, _, a, b = _fix_then_push(source, monkeypatch, later)
    note = publication_receipt.merge(root, rec['name'])
    assert note.startswith(f"branch checkpoint recorded: wt/{rec['name']} at {b}")
    assert f'tested head {a}, published head {b}: 1 commit(s) after the tested head' in note
    assert ('docs-only delta: NOTES.md' if docs_only else 'UNTESTED code delta: extra.py') in note
    saved = eph.read(root, rec['name'])['branch_checkpoint']
    assert saved['head'] == b and saved['tested_head'] == a
    assert saved['delta'] == {'delta_commits': 1, 'delta_files': [later], 'docs_only': docs_only}
    assert publication_receipt.merge(root, rec['name']) is None


@pytest.mark.parametrize('remote_state', ['older', 'diverged'])
def test_stale_cached_receipt_head_is_refused_naming_both_heads(source, monkeypatch, remote_state):
    """The receipt names a head the remote branch does not fast-forward from."""
    import json
    from shantytown import publication_receipt
    root, ws, rec, remote, a, b = _fix_then_push(source, monkeypatch, 'NOTES.md')
    path = ws / publication_receipt.FILE
    doc = json.loads(path.read_text())
    if remote_state == 'older':
        # The cached receipt is newer than what the branch actually holds.
        doc['publication']['head'] = b
        git(ws, 'push', '-q', '--force', 'origin', f"{a}:refs/heads/wt/{rec['name']}")
        published, cached = a, b
    else:
        git(ws, 'checkout', '-q', '--detach', rec['worktree_base_sha'])
        (ws / 'other.py').write_text('elsewhere\n')
        git(ws, 'add', 'other.py')
        git(ws, 'commit', '-qm', 'chore: unrelated')
        published = git(ws, 'rev-parse', 'HEAD')
        git(ws, 'checkout', '-q', f"wt/{rec['name']}")
        git(ws, 'push', '-q', '--force', 'origin', f"{published}:refs/heads/wt/{rec['name']}")
        cached = a
    path.write_text(json.dumps(doc))
    with pytest.raises(eph.Refused, match='remote head read-back differs') as refused:
        publication_receipt.merge(root, rec['name'])
    assert cached in str(refused.value) and published in str(refused.value)
    assert not eph.read(root, rec['name']).get('branch_checkpoint')


def test_pr_receipt_binds_the_forge_head_after_a_docs_push(source, monkeypatch):
    """An existing-PR receipt at the tested head; the PR branch then gained a
    docs commit. The recorded publication is the forge head, delta stated."""
    from shantytown import publication_receipt
    root, ws, rec, _, a, b = _fix_then_push(source, monkeypatch, 'NOTES.md')
    branch = f"wt/{rec['name']}"
    publication_receipt.submit(root, rec['name'], {
        'repo': rec['repo'], 'pr': 7, 'branch': branch, 'head': a, 'verified': True}, ws)
    monkeypatch.setattr('shantytown.code_change.opened', lambda *a, **k: None)
    pr = {'number': 7, 'head': {'sha': b, 'ref': branch, 'repo': {'full_name': rec['repo']}}}
    note = publication_receipt.merge(root, rec['name'], api=lambda path: pr)
    assert note.startswith('publication recorded; ')
    assert f'tested head {a}, published head {b}' in note and 'docs-only delta' in note
    pub = eph.read(root, rec['name'])['publication']
    assert pub['head'] == b and pub['tested_head'] == a and pub['delta']['docs_only'] is True
    # A forge head that is not a fast-forward of the tested head is refused.
    pr['head']['sha'] = rec['worktree_base_sha']
    current = eph.read(root, rec['name'])
    current.pop('publication')
    eph.write(root, current)
    with pytest.raises(eph.Refused, match='remote head read-back differs') as refused:
        publication_receipt.merge(root, rec['name'], api=lambda path: pr)
    assert a in str(refused.value) and rec['worktree_base_sha'] in str(refused.value)


# --- the job's declared PR title and body open its PR, not the newest commit

DECLARED = 'fix(guard): refuse the unsafe write'


def _two_fix_commits(ws):
    (ws / 'module.py').write_text('safety\n')
    git(ws, 'commit', '-qam', DECLARED)
    (ws / 'module.py').write_text('fixture\n')
    git(ws, 'commit', '-qam', 'fix(cli): load shapes in the preview fixture')
    return git(ws, 'rev-parse', 'HEAD')


def test_declared_title_and_body_title_the_done_pr(source):
    _, ws, rec = source
    head = _two_fix_commits(ws)
    # Without a declaration the newest equal-rank subject wins: the reported bug.
    assert checkpoint.final_metadata(rec, head, SUMMARY)[0] == 'fix(cli): load shapes in the preview fixture'
    checkpoint.declare_metadata(rec, DECLARED, 'Refuses the unsafe write.\n\nPre-existing failures: none')
    assert checkpoint.final_metadata(rec, head, SUMMARY) == (
        DECLARED, 'Refuses the unsafe write.\n\nPre-existing failures: none')
    # A later body-only declaration keeps the declared title.
    checkpoint.declare_metadata(rec, None, 'Second body.')
    assert checkpoint.final_metadata(rec, head, SUMMARY) == (DECLARED, 'Second body.')


def test_declared_title_alone_keeps_the_summary_as_body(source):
    _, ws, rec = source
    head = _two_fix_commits(ws)
    checkpoint.declare_metadata(rec, DECLARED, None)
    assert checkpoint.final_metadata(rec, head, SUMMARY) == (DECLARED, SUMMARY)


def test_declaring_a_non_conventional_title_is_refused(source):
    _, ws, rec = source
    with pytest.raises(eph.Refused, match='conventional'):
        checkpoint.declare_metadata(rec, 'Fix the thing', None)
    assert not (ws / checkpoint.DECLARED_FILE).exists()


@pytest.mark.parametrize('fault', ['other-job', 'symlink', 'bad-title', 'not-json'])
def test_unusable_declarations_are_ignored(source, tmp_path, fault):
    """The supervisor reads a job-writable file: anything not this job's own,
    well-formed declaration falls back to the commit subject."""
    import json
    _, ws, rec = source
    head = _two_fix_commits(ws)
    path = ws / checkpoint.DECLARED_FILE
    path.parent.mkdir(exist_ok=True)
    doc = {'job': rec['name'], 'title': DECLARED, 'body': 'declared'}
    if fault == 'other-job':
        path.write_text(json.dumps({**doc, 'job': 'eph-task-other'}))
    elif fault == 'symlink':
        target = tmp_path / 'elsewhere.json'
        target.write_text(json.dumps(doc))
        path.symlink_to(target)
    elif fault == 'bad-title':
        path.write_text(json.dumps({**doc, 'title': 'not conventional', 'body': None}))
    else:
        path.write_text('{')
    assert checkpoint.final_metadata(rec, head, SUMMARY) == (
        'fix(cli): load shapes in the preview fixture', SUMMARY)


def test_publish_before_the_pr_keeps_title_and_body_for_done(source, monkeypatch, capsys, tmp_path):
    """--publish before a PR exists used to answer metadata_deferred and drop both."""
    import json
    from shantytown import cli, publication_receipt
    from test_ephemeral import _st
    root, ws, rec = source
    (root / 'crew').mkdir(parents=True, exist_ok=True)
    head = _two_fix_commits(ws)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(cli, '_publication_api', lambda _: None)
    monkeypatch.setattr(checkpoint, 'publish', lambda r, h, **k: {
        'repo': r['repo'], 'branch': f"wt/{r['name']}", 'head': h, 'verified': True,
        'pr': None, 'branch_only': True})
    body = tmp_path / 'body.md'
    body.write_text('Refuses the unsafe write.')
    capsys.readouterr()
    assert _st(root, '--publish', '--head', head, '--pr-title', DECLARED,
               '--pr-body-file', str(body)) == cli.OK
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert 'metadata_deferred' in printed and 'metadata_refused' not in printed
    receipt = json.loads((ws / publication_receipt.FILE).read_text())['publication']
    assert receipt == {'repo': rec['repo'], 'branch': f"wt/{rec['name']}", 'head': head,
                       'verified': True, 'pr': None, 'branch_only': True}
    assert checkpoint.final_metadata(rec, head, SUMMARY) == (DECLARED, 'Refuses the unsafe write.')


def test_bound_haul_public_titles_and_private_landing_ids(source):
    from shantytown import publication_binding
    import json

    root, ws, rec = source
    git(ws, "commit", "--allow-empty", "-m", "feat(example): complete two changes")
    head = git(ws, "rev-parse", "HEAD")
    rec["bound_haul"] = dict(members=[
        dict(id="demo-one", title="First change", outcome="done"),
        dict(id="demo-two", title="Skipped change", outcome="blocked"),
        dict(id="demo-three", title="Last change", outcome="done")])
    _, body = checkpoint.final_metadata(rec, head, "Summary")
    assert "First change" in body and "Last change" in body
    assert "Skipped change" not in body and "demo-" not in body
    rec.update(pr=3, publication=dict(repo=rec["repo"], pr=3, branch=f"wt/{rec['name']}",
                                     verified=True, final=True, head=head),
               end_publication=dict(state="published", pr=3, head=head, final=True))
    with eph.lock(root):
        publication_binding.publish(root, rec, {})
    path = eph.ledger_dir(root) / (rec["name"] + eph.BINDING_SUFFIX)
    assert json.loads(path.read_text())["items"] == ["demo-one", "demo-three"]


def _end_idle(monkeypatch, root, name, cause='idle timeout'):
    """End a job the way the reaper does; return (record, comment, event, wake)."""
    from types import SimpleNamespace
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    rec = eph.read(root, name)
    rec.update(administrator='admin', harness='claude', spawned_by='lead1')
    eph.write(root, rec)
    comments, events, wakes = [], [], []
    ended, _ = eph.finish(root, name, 'failed', '', cause,
                          persist_event=lambda **k: events.append(k['detail']),
                          comment=lambda item, text: comments.append(text),
                          schedule_teardown=lambda *a: None, now=2,
                          card_of=lambda n: SimpleNamespace(name=n, role='lead', retired=None),
                          is_up=lambda card: True,
                          wake=lambda to, text: wakes.append(text) or True)
    return ended, comments[0], events[0], wakes[0]


def _pushes(monkeypatch):
    def push(rec, head, **kwargs):
        branch = f"wt/{rec['name']}"
        rec['branch_checkpoint'] = {'repo': rec['repo'], 'branch': branch, 'head': head}
        return {'repo': rec['repo'], 'branch': branch, 'head': head, 'verified': True,
                'pr': None, 'branch_only': True}
    monkeypatch.setattr(checkpoint, 'push_branch', push)


def _commit(ws, text='finished\n'):
    (ws / 'module.py').write_text(text)
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    return git(ws, 'rev-parse', 'HEAD')


def test_idle_ending_names_the_pushed_branch_and_commit(source, monkeypatch):
    from shantytown import job_evidence
    root, ws, rec = source
    head = _commit(ws)
    _pushes(monkeypatch)
    ended, *texts = _end_idle(monkeypatch, root, rec['name'])
    kept = f"work kept: branch wt/{rec['name']}, commit {head} (pushed, no PR)"
    assert ended['result']['verdict'] == 'failed'
    for text in texts:
        assert f'FAILED — ended by idle timeout; {kept}' in text
    receipt = job_evidence.summary(ended, 'run-1')
    assert f'Ended by idle timeout; {kept}.' in receipt and receipt.endswith('Evidence: run-1.')


@pytest.mark.parametrize('earlier', [False, True])
def test_idle_ending_never_calls_an_unverified_push_pushed(source, monkeypatch, earlier):
    from shantytown import job_evidence
    root, ws, rec = source
    branch, first = f"wt/{rec['name']}", _commit(ws)
    head = first
    if earlier:
        rec['branch_checkpoint'] = {'repo': rec['repo'], 'branch': branch, 'head': first}
        eph.write(root, rec)
        head = _commit(ws, 'more\n')

    def refuse(*a, **k):
        raise eph.Refused('push refused')
    monkeypatch.setattr(checkpoint, 'push_branch', refuse)
    ended, *texts = _end_idle(monkeypatch, root, rec['name'])
    assert ended['end_publication']['local_head'] == head and 'head' not in ended['end_publication']
    kept = (f'work kept: branch {branch}, commit {first} (pushed, no PR; push of newer commit {head} NOT verified)'
            if earlier else
            f'work kept: branch {branch}, commit {head} (push NOT verified; kept in the job worktree)')
    for text in [*texts, job_evidence.summary(ended, 'run-1')]:
        assert kept in text


def test_idle_ending_without_a_commit_is_unchanged(source, monkeypatch):
    root, _, rec = source
    _pushes(monkeypatch)
    ended, *texts = _end_idle(monkeypatch, root, rec['name'])
    assert ended['end_publication']['state'] == 'no-work'
    assert eph.report_head(ended).endswith('FAILED — ended by idle timeout')
    assert not any('work kept' in text for text in texts)


def test_idle_refusal_before_any_commit_claims_no_kept_work(source, monkeypatch):
    root, _, rec = source
    rec['publication_refusal'] = 'policy hold'
    eph.write(root, rec)
    ended, *texts = _end_idle(monkeypatch, root, rec['name'])
    assert ended['end_publication']['state'] == 'unpublished'
    assert not any('work kept' in text for text in texts)


def test_only_an_idle_ending_without_a_pr_adds_the_kept_line(source, monkeypatch):
    root, ws, rec = source
    head = _commit(ws)
    _pushes(monkeypatch)
    ended, *_ = _end_idle(monkeypatch, root, rec['name'], cause='timeout')
    assert ended['end_publication']['head'] == head
    assert eph.work_kept(ended) == ''
    idle = {**ended, 'result': {**ended['result'], 'cause': 'idle timeout'}}
    assert eph.work_kept(idle)
    assert eph.work_kept({**idle, 'pr': 7}) == ''
    # A lost create reply may have left a PR: never claim there is none.
    lost = {**idle, 'branch_checkpoint': {**idle['branch_checkpoint'], 'pr': 'unknown'}}
    assert '(pushed, PR state UNKNOWN)' in eph.work_kept(lost)


# --- DONE replaces the publication row; the job's own title outcome survives it

@pytest.mark.parametrize('kept', [True, False])
def test_done_carries_the_title_outcome_at_the_same_pr_and_head(source, monkeypatch, kept):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head,
                              verified=True, title_kept=kept)
    eph.write(root, rec)
    assert checkpoint.preserve(root, rec, api=api, verdict='done', summary=SUMMARY) == 'end publication: published'
    row = eph.read(root, rec['name'])['publication']
    assert row['final'] is True and row['title_kept'] is kept


@pytest.mark.parametrize('prior', [{'head': 'b' * 40, 'title_kept': True}, {'pr': 8, 'title_kept': True},
                                   {'repo': 'other/repo', 'title_kept': True}, {},
                                   {'title_kept': None}, {'title_kept': 1}, {'title_kept': 'kept'}])
def test_done_never_carries_another_or_invalid_title_outcome(source, monkeypatch, prior):
    _, rec, head, api, _, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    rec['publication'] = {**dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head,
                                 verified=True), **prior}
    receipt = checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert receipt['final'] is True and 'title_kept' not in receipt


@pytest.mark.parametrize('kept', [True, False])
def test_done_drops_the_outcome_when_it_writes_another_title(source, monkeypatch, kept):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    rec['publication'] = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head,
                              verified=True, title_kept=kept)
    receipt = checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert 'title' in writes[0][1] and 'title_kept' not in receipt


def test_receipt_title_outcome_configuration_defaults_off_and_rejects_non_bool(tmp_path):
    assert config._ephemeral(tmp_path, {}).receipt_title_kept is False
    assert config._ephemeral(tmp_path, {'receipt_title_kept': True}).receipt_title_kept is True
    for value in ('yes', 1, 0):
        with pytest.raises(config.ConfigError, match='receipt_title_kept must be true or false'):
            config._ephemeral(tmp_path, {'receipt_title_kept': value})


def _branch_push(pushed):
    def push(record, at, **kwargs):
        pushed.append(at)
        return {'repo': record['repo'], 'branch': f"wt/{record['name']}", 'head': at,
                'verified': True, 'pr': None, 'branch_only': True}
    return push


@pytest.mark.parametrize('subject', ['fix(module): finish the change', 'Finish the change'])
def test_no_pr_done_ending_pushes_the_branch_only_and_opens_no_pr(source, monkeypatch, subject):
    """A job spawned with --no-pr ended DONE and the end publication opened a PR
    anyway; a non-conventional head subject must not refuse its branch push."""
    from shantytown import job_evidence, task_publication
    root, ws, rec = source
    rec['no_pr'] = True
    eph.write(root, rec)
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', subject)
    head = git(ws, 'rev-parse', 'HEAD')
    monkeypatch.setattr(checkpoint.preflight, 'run', lambda *a, **k: pytest.fail('opened a PR'))
    monkeypatch.setattr(task_publication, 'publish', lambda *a, **k: pytest.fail('PR push'))
    pushed = []
    monkeypatch.setattr(checkpoint, 'push_branch', _branch_push(pushed))
    note = checkpoint.preserve(root, rec, api=lambda *a, **k: pytest.fail('PR API'),
                               verdict='done', summary=SUMMARY)
    branch = f"wt/{rec['name']}"
    assert pushed == [head]
    assert note == f"end publication: pushed branch only: {branch} at {head}; no PR (--no-pr)"
    saved = eph.read(root, rec['name'])
    assert saved['end_publication'] == {'state': 'pushed', 'head': head, 'branch': branch,
                                        'branch_only': True}
    assert not saved.get('pr') and 'publication_binding' not in saved
    saved['result'] = {'verdict': 'done'}
    assert f"Branch only: {branch}. SHA: {head}." in job_evidence.summary(saved, 'run-1')


def test_without_no_pr_a_done_ending_still_opens_its_pr(source, monkeypatch):
    """The control: the same DONE ending without --no-pr reaches PR creation."""
    _, ws, rec = source
    (ws / 'module.py').write_text('finished\n')
    git(ws, 'commit', '-qam', 'fix(module): finish the change')
    head = git(ws, 'rev-parse', 'HEAD')
    pushed, created = [], []
    monkeypatch.setattr(checkpoint, 'push_branch', _branch_push(pushed))

    class Created(Exception):
        pass

    def run(*args, **kwargs):
        created.append(kwargs.get('create'))
        raise Created
    monkeypatch.setattr(checkpoint.preflight, 'run', run)
    monkeypatch.setattr(checkpoint, '_sanitize', lambda api, repo, forge, values, **kw:
                        (dict(values), True, []))
    with pytest.raises(Created):
        checkpoint.publish(rec, head, api=lambda *a, **k: [], verdict='done', summary=SUMMARY)
    assert pushed == [head] and created == [True]


@pytest.mark.parametrize('visibility', ['public', 'unknown', 'offline'])
@pytest.mark.parametrize('suffix', ['', '\n\n' + checkpoint.SUMMARY_SECTION + '\n\nprivate'])
def test_public_ending_respects_persons_body(source, monkeypatch, visibility, suffix):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False,
                                               title=FEAT, visibility=visibility)
    path = f"repos/{rec['repo']}/pulls/7"
    api(path, {'body': NOTES + suffix}, method='PATCH')
    writes.clear()
    reads = []

    def request(route, *args, **kwargs):
        if route == f"repos/{rec['repo']}":
            reads.append(route)
            if visibility == 'offline':
                raise OSError()
        return api(route, *args, **kwargs)

    checkpoint.declare_metadata(rec, None, 'Other text')
    checkpoint.publish(rec, head, api=request, verdict='done', summary=SUMMARY)
    assert len(reads) == 1
    assert api(path)['body'] == NOTES
    assert writes == ([('patch', {'body': NOTES})] if suffix else [])


@pytest.mark.parametrize('visibility', ['public', 'unknown'])
@pytest.mark.parametrize('body', [
    'Notes\n\n~~~\n```entities-used\n~~~\n\nInstall instructions',
    'Notes\r\n````markdown\r\n```entities-used\r\nnone\r\n```\r\n````\r\nInstall instructions',
    'Example\n\n    <!-- st:result-summary -->\n\nRun setup',
])
def test_public_ending_preserves_markdown_examples(source, monkeypatch, visibility, body):
    _, rec, head, api, writes, _ = _existing_pr(
        source, monkeypatch, 'github', draft=False, title=FEAT, visibility=visibility, body=body)
    checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert api(f"repos/{rec['repo']}/pulls/7")['body'] == body
    assert writes == []


def test_metadata_follows_verified_own_push(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    _pending(source[1], rec, head=head)
    receipt = dict(rec['publication_binding'], head=rec['worktree_base_sha'], verified=True)
    result = checkpoint.update_metadata(rec, receipt, None, BODY, api=api)
    assert result['head'] == head
    assert writes == [('patch', {'body': BODY})]


@pytest.mark.parametrize('title,kept', [('fix(module): a narrower title', True), (FEAT, False)])
def test_title_outcome_follows_the_head_the_title_was_read_at(source, monkeypatch, title, kept):
    """The job's own later push advances the receipt; the outcome belongs to that head."""
    _, rec, head, api, _, _ = _existing_pr(source, monkeypatch, 'github', title=FEAT)
    _pending(source[1], rec, head=head)
    receipt = dict(rec['publication_binding'], head=rec['worktree_base_sha'], verified=True)
    outcome = {}
    result = checkpoint.update_metadata(rec, receipt, title, None, api=api, outcome=outcome)
    assert result['head'] == head and outcome == {'title_kept': kept}


def test_public_report_fields_stay_private(source, monkeypatch):
    from shantytown import cli
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    text = 'Findings\n```entities-used\nInternal reused\n```\npublication recorded'
    body = cli._public_review_body(rec, 'approve', head, text)
    assert 'Findings' in body and 'Internal' not in body and 'publication recorded' not in body
    checkpoint.update_metadata(rec, dict(rec['publication_binding'], verified=True), None, text, api=api)
    assert writes[0][1]['body'] == 'Findings'
    assert '--pr-body-file' in eph.task_pr_metadata(dict(rec, publication_public=True))


@pytest.mark.parametrize('current', [None, ' ', checkpoint.WIP_BODY + '\r\n\r\nBead: project-sample'])
def test_public_placeholder_uses_declaration(source, monkeypatch, current):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)
    api(f"repos/{rec['repo']}/pulls/7", {'body': current}, method='PATCH')
    writes.clear()
    checkpoint.declare_metadata(rec, None, NOTES)
    checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes == [('patch', {'body': NOTES})]


def test_missing_body_field_does_not_authorize_replacement(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', draft=False, title=FEAT)

    def partial(*args, **kwargs):
        info = api(*args, **kwargs)
        info.pop('body', None)
        return info

    checkpoint.publish(rec, head, api=partial, verdict='done', summary=SUMMARY)
    assert writes == []


def test_metadata_rejects_receipt_from_different_branch(source, monkeypatch):
    _, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    _pending(source[1], rec, head=head, branch='another')
    receipt = dict(rec['publication_binding'], head=rec['worktree_base_sha'], verified=True)
    with pytest.raises(eph.Refused, match='head moved'):
        checkpoint.update_metadata(rec, receipt, None, BODY, api=api)
    assert writes == []


@pytest.mark.parametrize('visibility', ['public', 'offline'])
def test_existing_pr_rechecks_private_visibility_after_push(source, monkeypatch, visibility):
    _, rec, head, api, writes, pushed = _existing_pr(source, monkeypatch, 'github', visibility='private')

    def request(route, *args, **kwargs):
        if route == f"repos/{rec['repo']}" and pushed:
            if visibility == 'offline':
                raise OSError()
            return dict(api(route), visibility='public', private=False)
        return api(route, *args, **kwargs)

    result = checkpoint.publish(rec, head, api=request, verdict='done', summary=SUMMARY)
    assert result['final']
    body = writes[0][1]['body']
    assert SUMMARY not in body and rec['item'] not in body
    assert 'Tests: see the checks of this pull request' in body


@pytest.mark.parametrize('visibility', ['public', 'offline', 'private'])
@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('ending', ['', '\n', '\r\n', '\n\n', '  \t\r\n '])
def test_public_repair_removes_private_trailer_without_replacing_prose(
        source, monkeypatch, visibility, newline, ending):
    prose = 'Was publication recorded correctly?\r\n' + NOTES + '  \r\n'
    trailer = newline * 2 + 'Bead: ' + source[2]['item']
    _, rec, head, api, writes, pushed = _existing_pr(
        source, monkeypatch, 'github', draft=False, title=FEAT, visibility=visibility,
        body=prose + trailer + ending)

    def request(route, *args, **kwargs):
        if visibility == 'private' and pushed and route == f"repos/{rec['repo']}":
            return dict(api(route), visibility='public', private=False)
        return api(route, *args, **kwargs)

    checkpoint.record_body_set(rec, 7)
    checkpoint.publish(rec, head, api=request, verdict='done', summary=SUMMARY)
    assert writes == [('patch', {'body': prose})]
    assert api(f"repos/{rec['repo']}/pulls/7")['body'] == prose


@pytest.mark.parametrize('example', ['Notes.\n\n{}\nMore notes.', '```text\n\n{}\n```', '~~~\n\n{}\n~~~'])
def test_public_repair_preserves_authored_item_examples(source, monkeypatch, example):
    body = example.format('Bead: ' + source[2]['item'])
    _, rec, head, api, writes, _ = _existing_pr(
        source, monkeypatch, 'github', draft=False, title=FEAT, body=body)
    checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes == []


def test_private_repair_keeps_terminated_item_link(source, monkeypatch):
    body = NOTES + '\n\nBead: ' + source[2]['item'] + '\n'
    _, rec, head, api, writes, _ = _existing_pr(
        source, monkeypatch, 'github', draft=False, title=FEAT, visibility='private', body=body)
    checkpoint.record_body_set(rec, 7)
    checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes[0][1]['body'] == checkpoint.kept_body(body, SUMMARY) + '\n\nBead: ' + rec['item']


@pytest.mark.parametrize('fence', ['~~~', '```'])
def test_private_ending_closes_fence_before_report_and_public_repair(source, monkeypatch, fence):
    prose = f'Notes.\n\n{fence}text\nsample'
    _, rec, _, api, writes = _job_set_body(source, monkeypatch, body=prose, visibility='private')
    path = f"repos/{rec['repo']}/pulls/7"
    checkpoint.finalize(rec, rec['publication'], FEAT, SUMMARY, api=api)
    private = api(path)['body']
    assert SUMMARY in private and rec['item'] in private
    checkpoint.finalize(rec, rec['publication'], FEAT, SUMMARY, api=api, public=True)
    assert api(path)['body'] == f'{prose}\n{fence}'
    assert private.startswith(f'{prose}\n{fence}\n\n{checkpoint.SUMMARY_SECTION}')
    writes.clear()
    checkpoint.finalize(rec, rec['publication'], FEAT, SUMMARY, api=api, public=True)
    assert writes == []


@pytest.mark.parametrize('fence', ['~~~', '```'])
@pytest.mark.parametrize('section', ['', f'\n\n{checkpoint.SUMMARY_SECTION}\n\n{SUMMARY}'])
def test_public_repair_removes_legacy_values_inside_unclosed_fence(source, monkeypatch, fence, section):
    prose = f'Notes.\n\n{fence}'
    body = prose + section + '\n\nBead: ' + source[2]['item'] + '\r\n'
    _, rec, head, api, writes, _ = _existing_pr(
        source, monkeypatch, 'github', draft=False, title=FEAT, body=body)
    checkpoint.publish(rec, head, api=api, verdict='done', summary=SUMMARY)
    assert writes == [('patch', {'body': prose})]


def test_approved_metadata_readback_and_repeat(source, monkeypatch, publication_tool):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github')
    eph.write(root, rec)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    body = BODY
    for _ in range(2):
        checkpoint.update_metadata(rec, receipt, None, body, api=api, root=root)
        body = writes[-1][1]['body']
        assert body.count("Sent by") == 1 and body.endswith("`eph-task-abc123`")
    assert [doc['operation'] for doc in publication_tool] == ['pull.edit'] * 2


def test_private_summary_follows_the_original_body_before_signature(source, monkeypatch, publication_tool):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', visibility='private')
    eph.write(root, rec)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    checkpoint.update_metadata(rec, receipt, None, BODY, api=api, root=root)
    checkpoint.finalize(rec, receipt, checkpoint.WIP_TITLE, SUMMARY, api=api, root=root, public=False)
    final = api(f"repos/{rec['repo']}/pulls/7")['body']
    assert final.startswith(BODY) and SUMMARY in final
    assert final.count('Bead:') == final.count('Sent by') == 1
    assert final.endswith("`eph-task-abc123`")


@pytest.mark.parametrize('refused', [False, True])
def test_title_outcome_needs_an_allowed_description(source, monkeypatch, publication_tool, refused):
    root, rec, head, api, writes, _ = _existing_pr(source, monkeypatch, 'github', title=FEAT)
    eph.write(root, rec)
    receipt = dict(repo=rec['repo'], pr=7, branch=f"wt/{rec['name']}", head=head, verified=True)
    job = dict(rec, spawned_at=99) if refused else rec
    outcome = {}
    if refused:
        with pytest.raises(eph.Refused, match='operator'):
            checkpoint.update_metadata(job, receipt, FEAT, BODY, api=api, root=root, outcome=outcome)
        assert not writes and not publication_tool and outcome == {}
    else:
        checkpoint.update_metadata(job, receipt, FEAT, BODY, api=api, root=root, outcome=outcome)
        assert outcome == {'title_kept': False} and writes[0][1]['body'].endswith("`eph-task-abc123`")
