"""Publication guards fail before external writes and do not echo private tokens."""
import subprocess

import pytest

from shantytown import publication_text as guard, pr_preflight as p
from test_pr_preflight import Forge, REPO, candidate  # noqa: F401
from test_task_publication import repair, git  # noqa: F401
from test_push_every_remote import two_remotes  # noqa: F401


@pytest.mark.parametrize('text,kind', [
    ('aegis-private123.2', 'item-id'), ('za4f.3', 'item-id'),
    ('node.lan', 'internal-host'), ('router.svc', 'internal-host'),
    ('/srv/fleet/private', 'internal-path'), ('/home/' + 'operator/gt/repo', 'internal-path'),
    ('a1' * 32, 'digest'),
])
def test_token_classes_have_positions_without_values(text, kind):
    with pytest.raises(guard.Refused) as error:
        guard.scan([('PR body', 'safe\n' + text)])
    assert kind + ' at 2:1' in str(error.value)
    assert text not in str(error.value)


def test_public_commit_sha_is_allowed():
    guard.scan([('PR body', 'Commit ' + 'a1' * 20 + ' (a1b2c3d)')])


@pytest.mark.parametrize('visibility', ['public', 'private'])
def test_pr_body_internal_item_refused_only_on_public(candidate, monkeypatch, visibility):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': visibility}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *a: 'safe commit\0')
    args = ('unused', REPO, 'main', 'aegis-private123', 'Fix aegis-private123', 'fix: publish', [])
    if visibility == 'public':
        with pytest.raises(p.Refused, match='item-id at'):
            p.run(*args, create=True, api=api)
        assert not forge.writes
    else:
        assert p.run(*args, create=True, api=api)['created']
        assert 'aegis-private123' in forge.writes[0]['body']


def test_public_pr_template_omits_internal_evidence(candidate, monkeypatch):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': 'public'}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *a: 'safe commit\0')
    p.run('unused', REPO, 'main', 'aegis-private123', 'Concrete change', 'fix: publish', [],
          create=True, api=api)
    assert forge.writes[0]['body'] == 'Concrete change'


@pytest.mark.parametrize('visibility', [None, 'unknown', True])
def test_unreadable_visibility_refuses(candidate, visibility):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': visibility}
        return forge(path, body)
    with pytest.raises(p.Refused, match='visibility unreadable'):
        p.run('unused', REPO, 'main', 'project-new', 'body', 'title', [], create=True, api=api)
    assert not forge.writes


def test_existing_pr_commit_host_refused_before_push(repair):
    from shantytown import ephemeral as eph, task_publication as pub
    rec, head, info, run, calls, remote, _ = repair
    assert git('-C', rec['workspace'], 'commit', '--allow-empty', '-m', 'fix: node.lan').returncode == 0
    head = git('-C', rec['workspace'], 'rev-parse', 'HEAD').stdout.strip()
    def gh(path):
        return {'visibility': 'public'} if path == 'repos/o/n' else info
    with pytest.raises(eph.Refused, match='internal-host') as error:
        pub.publish(rec, head, gh=gh, git=run)
    assert 'node.lan' not in str(error.value)
    assert not any(c[2] == 'push' for c in calls)


def test_every_commit_body_is_scanned_including_merges():
    with pytest.raises(guard.Refused, match='commit 2: internal-host'):
        guard.commits(lambda *a: 'safe\0merge\n\nnode.lan\0safe\0', 'b' * 40, 'a' * 40)


def test_push_checks_target_visibility_and_range(monkeypatch):
    calls = []
    def api(path):
        calls.append(path)
        return {'visibility': 'public'} if path == 'repos/example/project' else {'sha': 'b' * 40}
    monkeypatch.setattr(p, 'github', api)
    def run(checkout, *args):
        calls.append(args)
        return 0, ('a' * 40 if args[0] == 'rev-parse' else 'fix: node.lan\0' if args[0] == 'log' else '')
    with pytest.raises(guard.Refused, match='internal-host'):
        guard.check_push('unused', ['https://github.com/example/project.git'], 'topic', 'topic', run=run)
    assert ('log', '--format=%B%x00', 'b' * 40 + '..' + 'a' * 40) in calls


def test_peer_push_refuses_before_dispatch(two_remotes, monkeypatch):
    from shantytown import workspace
    _, ws, _, _ = two_remotes
    real = workspace._git
    def run(checkout, *args):
        if args[:2] == ('remote', 'get-url'):
            return 0, 'https://github.com/example/project.git'
        if args[0] == 'log':
            return 0, 'fix: node.lan\0'
        if args[0] == 'fetch':
            return 0, ''
        return real(checkout, *args)
    monkeypatch.setattr(p, 'github', lambda path: {'visibility': 'public'}
                        if path == 'repos/example/project' else {'sha': 'b' * 40})
    result = workspace.push_every_remote(ws, 'HEAD', 'topic', run=run,
                    push_run=lambda *a: pytest.fail('unsafe push dispatched'))
    assert len(result) == 1 and not result[0].ok
    assert 'internal-host' in result[0].reason


@pytest.mark.parametrize('status', [404, 422])
def test_new_branch_uses_target_default_history(monkeypatch, status):
    def api(path):
        if path == 'repos/example/project':
            return {'visibility': 'public', 'default_branch': 'main'}
        if path.endswith('/topic'):
            raise p.GitHubError('GET', path, 1, status, 'no such commit')
        assert path.endswith('/main')
        return {'sha': 'b' * 40}
    monkeypatch.setattr(p, 'github', api)
    calls = []
    def run(checkout, *args):
        calls.append(args)
        return 0, 'a' * 40 if args[0] == 'rev-parse' else 'safe\0'
    guard.check_push('unused', ['https://github.com/example/project.git'], 'HEAD', 'topic', run=run)
    assert ('log', '--format=%B%x00', 'b' * 40 + '..' + 'a' * 40) in calls


@pytest.fixture
def token_tracker(monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.tracker_result import ItemNotFound
    calls = []
    def get(identifier):
        calls.append(identifier)
        if identifier == 'aegis-n0wc':
            return SimpleNamespace(id=identifier)
        raise ItemNotFound('exact item absent')
    monkeypatch.setattr(cli, '_raw_tracker', lambda args: SimpleNamespace(get=get))
    return calls


@pytest.mark.parametrize('body,refused', [
    ('Support utf8, ipv4, ipv6, sha1, md5s, h264, arm7 and x509', False),
    ('Fix za4f.21 and n0wc.5.6', True),
    ('Fix n0wc', True),
])
def test_public_body_requires_item_proof(candidate, monkeypatch, token_tracker, body, refused):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': 'public'}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *a: 'safe commit\0')
    args = ('unused', REPO, 'main', 'project-new', body, 'fix: publish', [])
    if refused:
        with pytest.raises(p.Refused, match='item-id at') as error:
            p.run(*args, create=True, api=api)
        assert body not in str(error.value)
        assert not forge.writes
    else:
        assert p.run(*args, create=True, api=api)['created']
        assert forge.writes[0]['body'] == body


def test_item_lookup_cached_across_metadata_and_commits(token_tracker):
    checker = guard.item_checker()
    guard.scan([('PR title', 'utf8 UTF8'), ('PR body', 'utf8')], item_exists=checker)
    guard.commits(lambda *a: 'utf8\0utf8\0', 'b' * 40, 'a' * 40, item_exists=checker)
    assert token_tracker == ['aegis-utf8']


def test_child_item_needs_no_tracker():
    with pytest.raises(guard.Refused, match='item-id at'):
        guard.scan([('PR body', 'za4f.21')], item_exists=lambda token: pytest.fail('unnecessary read'))


@pytest.mark.parametrize('result', ['error', None, 'false'])
def test_unreadable_item_proof_refuses_without_value(result):
    def lookup(token):
        if result == 'error':
            raise RuntimeError('private tracker details: ' + token)
        return result
    with pytest.raises(guard.Refused, match='tracker unreadable') as error:
        guard.scan([('PR body', 'safe\nutf8')], item_exists=lookup)
    assert '2:1' in str(error.value)
    assert 'utf8' not in str(error.value)
    assert 'private tracker' not in str(error.value)


@pytest.mark.parametrize('text', ['n0wc.', '(n0wc)', 'N0WC', 'n0wc,'])
def test_bare_item_punctuation_and_case(token_tracker, text):
    with pytest.raises(guard.Refused, match='item-id at'):
        guard.scan([('PR body', text)])
    assert token_tracker == ['aegis-n0wc']


def test_native_tracker_read_used_instead_of_legacy_get(monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.tracker_result import ItemNotFound
    def read(identifier):
        assert identifier == 'aegis-utf8'
        raise ItemNotFound('proven absence')
    monkeypatch.setattr(cli, '_raw_tracker', lambda args: SimpleNamespace(
        get=lambda item: pytest.fail('legacy get cannot prove native absence'), defer_read=read))
    guard.scan([('PR body', 'utf8')])


@pytest.mark.parametrize('outcome', ['ambiguous', 'mismatch'])
def test_tracker_ambiguous_miss_or_wrong_identity_refuses(monkeypatch, outcome):
    from types import SimpleNamespace
    from shantytown import cli
    def get(identifier):
        if outcome == 'ambiguous':
            raise LookupError('unreadable or absent')
        return SimpleNamespace(id='another-item')
    monkeypatch.setattr(cli, '_raw_tracker', lambda args: SimpleNamespace(get=get))
    with pytest.raises(guard.Refused, match='tracker unreadable'):
        guard.scan([('PR body', 'utf8')])


@pytest.mark.parametrize("visibility", ["public", "private", "internal"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_preflight_primary_item_appendix_by_visibility(candidate, monkeypatch, visibility, dry_run):
    forge = Forge()
    def api(path, body=None):
        if path == f"repos/{REPO}":
            return {"id": 123, "full_name": REPO, "visibility": visibility}
        return forge(path, body)
    monkeypatch.setattr(p, "git", lambda *args: "safe commit\0")
    result = p.run("unused", REPO, "main", "project-new", "Concrete change", "fix: publish", [],
                   create=True, dry_run=dry_run, api=api)
    body = result["body"] if dry_run else forge.writes[0]["body"]
    assert ("Bead: project-new" in body) == (visibility != "public")
    if visibility == "public":
        assert body == "Concrete change"
