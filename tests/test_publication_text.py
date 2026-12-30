"""Publication guards fail before external writes and do not echo private tokens."""
from forge_fixtures import GITHUB, FORGEJO
import hashlib
import subprocess
from pathlib import Path

import pytest

from shantytown import publication_text as guard, pr_preflight as p
from test_pr_preflight import Forge, REPO, candidate  # noqa: F401
from test_task_publication import repair, git  # noqa: F401
from test_push_every_remote import two_remotes  # noqa: F401


@pytest.fixture(autouse=True)
def publication_policy(tmp_path, monkeypatch):
    root = tmp_path / ".shanty"
    root.mkdir()
    (root / "shantytown.toml").write_text(r"""[publication]
item_prefix = "example-"
[publication.denylist]
item-id = '\b(?:example-[a-z0-9]+(?:\.[a-z0-9]+)*|[a-z0-9]{4}(?:\.[0-9]+)+)\b'
internal-host = '\b[a-z0-9.-]+\.example\.test\b'
internal-path = '/example/(?:private|work)(?=/|\b)'
""")
    monkeypatch.setattr("shantytown.cli._default_root", lambda: root)
    return root


@pytest.mark.parametrize('text,kind', [
    ('example-private123.2', 'item-id'), ('r1ab.3', 'item-id'),
    ('node.example.test', 'internal-host'), ('router.example.test', 'internal-host'),
    ('/example/private/private', 'internal-path'), ('/example/work/repo', 'internal-path'),
    ('a1' * 32, 'digest'),
])
def test_token_classes_have_positions_without_values(text, kind):
    with pytest.raises(guard.Refused) as error:
        guard.scan([('PR body', 'safe\n' + text)])
    assert kind + ' at 2:1' in str(error.value)
    assert text not in str(error.value)


def test_public_commit_sha_is_allowed():
    guard.scan([('PR body', 'Commit ' + 'a1' * 20 + ' (a1b2c3d)')])


@pytest.mark.parametrize('line,allowed', [
    ('  --sha256 HASH', True),
    ('  --sha256 HASH \\', True),
    ("printf '%s  %s\\n' HASH \"tool.tar.gz\" | sha256sum --check", True),
    ("printf '%s  %s\\n' HASH \"tool\" | sha256sum --check --status", True),
    ('assert_eq!(format!("{:x}", Sha256::digest(bytes)), "HASH");', True),
    ('assert_eq!(\n    format!("{:x}", Sha256::digest(bytes)),\n    "HASH",\n);', True),
    ('HASH', False),
    ('The checksum is HASH', False),
    ('// HASH', False),
    ('  --sha256 HASH extra', False),
    ('  --sha256 HASH # comment', False),
    ("printf '%s  %s\\n' HASH \"tool\"", False),
    ("printf '%s  %s\\n' HASH \"tool\" | sha256sum --check; echo ok", False),
    ('let expected = "HASH";', False),
    ('assert_eq!(value, "HASH");', False),
    ('assert_eq!(format!("{:x}", Other::digest(bytes)), "HASH");', False),
    ('assert_eq!(format!("{:x}", Sha256::digest(bytes)), value, "HASH");', False),
    ('// assert_eq!(format!("{:x}", Sha256::digest(bytes)), "HASH");', False),
    ('/*\nassert_eq!(format!("{:x}", Sha256::digest(bytes)), "HASH");\n*/', False),
    ('/* nested /* comment */\nassert_eq!(format!("{:x}", Sha256::digest(bytes)), "HASH");\n*/', False),
    ('let text = "\nassert_eq!(format!(\\"{:x}\\", Sha256::digest(bytes)), \\"HASH\\");\n";', False),
])
def test_release_checksum_forms(line, allowed):
    patch = ('diff --git a/src/pins.rs b/src/pins.rs\n+++ b/src/pins.rs\n'
             '@@ -0,0 +1 @@\n' + '\n'.join('+' + part for part in
             line.replace('HASH', 'ab' * 32).splitlines()) + '\n')
    def read(*args):
        if args[0] == 'merge-base':
            return 'b' * 40
        return patch if '--patch' in args else 'fix: pin release\0'
    if allowed:
        guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)
    else:
        with pytest.raises(guard.Refused, match='digest'):
            guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('line,allowed', [
    ('file: tool.tar.gz\nref: v1.0\nsha256: HASH', True),
    ('{"file": "tool.tar.gz", "sha256": "HASH"}', True),
    ('url: https://example.org/releases/v1/tool.tar.gz\nsha256: HASH', True),
    ('https://example.org/releases/download/v1/tool.tar.gz\nsha256: HASH', True),
    ('tool_sha256: HASH\ntag: v1', True),
    ('artifact: tool.tar.gz\nchecksum: HASH', True),
    ('HASH', False),
    ('file: tool.tar.gz\nHASH', False),
    ('file: tool.tar.gz\nsha256: HASH', True),
    ('file: tool.tar.gz\n\nsha256: HASH', False),
    ('file: tool.tar.gz\nmode: binary\nsha256: HASH', False),
    ('file: tool.tar.gz\ntoken: HASH', False),
    ('file: tool.tar.gz\nsecret: HASH', False),
    ('file: tool.tar.gz\nkey: HASH', False),
    ('file: tool.tar.gz\nsecret_sha256: HASH', False),
    ('# file: tool.tar.gz\nsha256: HASH', False),
    ('sha256: HASH # file: tool.tar.gz', False),
    ('sha256: HASH', False),
    ('{"file": "tool.tar.gz", "key": "HASH"}', False),
    ('file: tool.tar.gz\nsha256: HASH # OTHER', False),
    ('file: tool.tar.gz\ntoken: SHORT', False),
    ('file: tool.tar.gz\ntoken: BASE64', False),
])
def test_artifact_checksum_pins(line, allowed):
    # Credential checks must still reject shorter hex and base64 values.
    text = (line.replace('HASH', 'ab' * 32).replace('OTHER', 'cd' * 32)
            .replace('SHORT', 'ab' * 20).replace('BASE64', 'QmFzZTY0' * 8))
    patch = ('diff --git a/pins.yaml b/pins.yaml\n+++ b/pins.yaml\n'
             '@@ -0,0 +1,10 @@\n' +
             '\n'.join('+' + part for part in text.splitlines()) + '\n')
    def read(*args):
        if args[0] == 'merge-base':
            return 'b' * 40
        return patch if '--patch' in args else 'fix: pin release\0'
    if allowed:
        guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)
    else:
        with pytest.raises(guard.Refused, match='digest|token'):
            guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)



@pytest.mark.parametrize('surrounding,allowed', [
    ('assert_eq!(\n    format!("{:x}", Sha256::digest(fs::read(&path).expect("pinned binary"))),\n    "HASH"\n);', True),
    ('assert_eq!(\n    format!("{:x}", Sha256::digest(bytes)),\n    "HASH",\n);', True),
    ('assert_eq!(\n    value,\n    "HASH"\n);', False),
    ('/*\nassert_eq!(\n    format!("{:x}", Sha256::digest(bytes)),\n    "HASH"\n);\n*/', False),
    ('assert_eq!(\n    format!("{:x}", Sha256::digest(bytes)),\n    expected,\n    "HASH"\n);', False),
    ('assert_eq!(format!("{:x}", Sha256::digest(bytes)), "NEW");\nlet unrelated = [\n    "HASH"\n];', False),
])
def test_one_line_checksum_pin_uses_post_image(repair, surrounding, allowed):
    rec, _, _, _, _, _, _ = repair
    ws = rec['workspace']
    source = Path(ws) / 'pins.rs'
    original = surrounding.replace('NEW', 'ab' * 32).replace('HASH', 'cd' * 32)
    source.write_text('fn check() {\n' + original + '\n}\n')
    assert git('-C', ws, 'add', 'pins.rs').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'test: original pin').returncode == 0
    base = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    source.write_text(source.read_text().replace('cd' * 32, 'ab' * 32))
    assert git('-C', ws, 'commit', '-am', 'test: update pin').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    reads = []
    def read(*args):
        reads.append(args)
        result = git('-C', ws, *args)
        assert result.returncode == 0
        return result.stdout
    if allowed:
        guard.commits(read, base, head, item_exists=lambda _: False)
    else:
        with pytest.raises(guard.Refused, match='digest'):
            guard.commits(read, base, head, item_exists=lambda _: False)
    assert ('show', head + ':pins.rs') in reads


def test_release_checksum_assertion_cannot_cross_hunks():
    patch = ('diff --git a/pins.rs b/pins.rs\n+++ b/pins.rs\n'
             '@@ -1 +1 @@\n+assert_eq!(format!("{:x}", Sha256::digest(bytes)),\n'
             '@@ -20 +20 @@\n+"' + 'ab' * 32 + '");\n')
    def read(*args):
        if args[0] == 'merge-base':
            return 'b' * 40
        return patch if '--patch' in args else 'fix: pin release\0'
    with pytest.raises(guard.Refused, match='digest'):
        guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)


def test_release_checksum_exception_never_applies_to_metadata():
    with pytest.raises(guard.Refused, match='digest'):
        guard.scan([('PR body', '--sha256 ' + 'ab' * 32)])


def test_release_checksum_keeps_configured_digest_check(publication_policy):
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("digest = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-digest'):
        guard.scan([('added lines', '--sha256 ' + 'ab' * 32)], release_checksums=True)


@pytest.mark.parametrize('visibility', ['public', 'private'])
def test_pr_body_internal_item_refused_only_on_public(candidate, monkeypatch, visibility):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': visibility}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *a: 'b' * 40 if 'merge-base' in a else 'safe commit\0')
    args = ('unused', REPO, 'main', 'example-private123', 'Fix example-private123', 'fix: publish', [])
    if visibility == 'public':
        with pytest.raises(p.Refused, match='item-id at'):
            p.run(*args, create=True, api=api)
        assert not forge.writes
    else:
        assert p.run(*args, create=True, api=api)['created']
        assert 'example-private123' in forge.writes[0]['body']


def test_public_pr_template_omits_internal_evidence(candidate, monkeypatch):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': 'public'}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *a: 'b' * 40 if 'merge-base' in a else 'safe commit\0')
    p.run('unused', REPO, 'main', 'example-private123', 'Concrete change', 'fix: publish', [],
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
    assert git('-C', rec['workspace'], 'commit', '--allow-empty', '-m', 'fix: node.example.test').returncode == 0
    head = git('-C', rec['workspace'], 'rev-parse', 'HEAD').stdout.strip()
    def gh(path):
        return {'visibility': 'public'} if path == 'repos/o/n' else info
    with pytest.raises(eph.Refused, match='internal-host') as error:
        pub.publish(rec, head, gh=gh, git=run)
    assert 'node.example.test' not in str(error.value)
    assert not any(c[2] == 'push' for c in calls)


def test_branch_commit_bodies_are_scanned():
    with pytest.raises(guard.Refused, match='commit 2: configured-internal-host'):
        guard.commits(lambda *a: 'b' * 40 if a[0] == 'merge-base' else 'safe\0fix\n\nnode.example.test\0safe\0', 'b' * 40, 'a' * 40)


def test_push_checks_target_visibility_and_range(monkeypatch):
    calls = []
    def api(path):
        calls.append(path)
        return {'visibility': 'public'} if path == 'repos/example/project' else {'sha': 'b' * 40}
    monkeypatch.setattr(p, 'github', api)
    def run(checkout, *args):
        calls.append(args)
        return 0, ('b' * 40 if args[0] == 'merge-base' else 'a' * 40 if args[0] == 'rev-parse' else 'fix: node.example.test\0' if args[0] == 'log' else '')
    with pytest.raises(guard.Refused, match='internal-host'):
        guard.check_push('unused', ['https://github.com/example/project.git'], 'topic', 'topic', run=run)
    assert ('log', '--first-parent', '--no-merges', '--format=%B%x00', 'b' * 40 + '..' + 'a' * 40) in calls


def test_peer_push_refuses_before_dispatch(two_remotes, monkeypatch):
    from shantytown import workspace
    _, ws, _, _ = two_remotes
    real = workspace._git
    def run(checkout, *args):
        if args[:2] == ('remote', 'get-url'):
            return 0, 'https://github.com/example/project.git'
        if args[0] == 'merge-base':
            return 0, 'b' * 40
        if args[0] == 'log':
            return 0, 'fix: node.example.test\0'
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
        return 0, 'b' * 40 if args[0] == 'merge-base' else 'a' * 40 if args[0] == 'rev-parse' else 'safe\0'
    guard.check_push('unused', ['https://github.com/example/project.git'], 'HEAD', 'topic', run=run)
    assert ('log', '--first-parent', '--no-merges', '--format=%B%x00', 'b' * 40 + '..' + 'a' * 40) in calls


@pytest.fixture
def token_tracker(monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.tracker_result import ItemNotFound
    calls = []
    def get(identifier):
        calls.append(identifier)
        if identifier == 'example-r2cd':
            return SimpleNamespace(id=identifier)
        raise ItemNotFound('exact item absent')
    monkeypatch.setattr(cli, '_raw_tracker', lambda args: SimpleNamespace(get=get))
    return calls


@pytest.mark.parametrize('body,refused', [
    ('Support utf8, ipv4, ipv6, sha1, md5s, h264, arm7 and x509', False),
    ('Fix r1ab.21 and r2cd.5.6', True),
    ('Fix r2cd', True),
])
def test_public_body_requires_item_proof(candidate, monkeypatch, token_tracker, body, refused):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': 'public'}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *a: 'b' * 40 if 'merge-base' in a else 'safe commit\0')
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
    guard.commits(lambda *a: 'b' * 40 if a[0] == 'merge-base' else 'utf8\0utf8\0', 'b' * 40, 'a' * 40, item_exists=checker)
    assert token_tracker == ['example-utf8']


def test_child_item_needs_no_tracker():
    with pytest.raises(guard.Refused, match='item-id at'):
        guard.scan([('PR body', 'r1ab.21')], item_exists=lambda token: pytest.fail('unnecessary read'))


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


@pytest.mark.parametrize('text', ['r2cd.', '(r2cd)', 'R2CD', 'r2cd,'])
def test_bare_item_punctuation_and_case(token_tracker, text):
    with pytest.raises(guard.Refused, match='item-id at'):
        guard.scan([('PR body', text)])
    assert token_tracker == ['example-r2cd']


def test_native_tracker_read_used_instead_of_legacy_get(monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.tracker_result import ItemNotFound
    def read(identifier):
        assert identifier == 'example-utf8'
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
    monkeypatch.setattr(p, "git", lambda *args: "b" * 40 if "merge-base" in args else "safe commit\0")
    result = p.run("unused", REPO, "main", "project-new", "Concrete change", "fix: publish", [],
                   create=True, dry_run=dry_run, api=api)
    body = result["body"] if dry_run else forge.writes[0]["body"]
    assert ("Bead: project-new" in body) == (visibility != "public")
    if visibility == "public":
        assert body == "Concrete change"


def test_no_configuration_only_checks_generic_shapes(publication_policy):
    (publication_policy / "shantytown.toml").unlink()
    guard.scan([("PR body", "example-private123 node.example.test /example/private r2cd utf8")])
    with pytest.raises(guard.Refused, match="digest at"):
        guard.scan([("PR body", "ab" * 32)])


@pytest.mark.parametrize("declaration", [
    "denylist = []", "denylist = { host = 42 }", "denylist = { host = '[' }",
    "denylist = { 'unsafe class' = 'secret' }", "item_prefix = 42",
    "unknown = true",
])
def test_invalid_policy_refuses_without_values(publication_policy, declaration):
    (publication_policy / "shantytown.toml").write_text("[publication]\n" + declaration)
    with pytest.raises(guard.Refused, match="configuration unreadable") as error:
        guard.scan([("PR body", "safe")])
    assert declaration not in str(error.value)


def test_deployment_cannot_override_digest(publication_policy):
    with (publication_policy / "shantytown.toml").open("a") as stream:
        stream.write("digest = 'example-only'\n")
    with pytest.raises(guard.Refused, match="digest at"):
        guard.scan([("PR body", "ab" * 32)])


def test_policy_reloaded_between_publications(publication_policy):
    guard.scan([("PR body", "new.example.invalid")])
    (publication_policy / "shantytown.toml").write_text(
        "[publication.denylist]\nhost = 'example'\n")
    with pytest.raises(guard.Refused, match="configured-host at"):
        guard.scan([("PR body", "new.example.invalid")])


def test_private_target_refuses_invalid_policy(candidate, monkeypatch, publication_policy):
    (publication_policy / "shantytown.toml").write_text("[publication]\ndenylist = []\n")
    forge = Forge()
    def api(path, body=None):
        if path == f"repos/{REPO}":
            return {"id": 123, "full_name": REPO, "visibility": "private"}
        return forge(path, body)
    with pytest.raises(p.Refused, match="configuration unreadable"):
        p.run("unused", REPO, "main", "example-new", "body", "title", [], create=True, api=api)


def test_missing_prefix_does_not_contact_tracker(publication_policy, monkeypatch):
    (publication_policy / "shantytown.toml").write_text("[publication.denylist]\nhost = 'example'\n")
    monkeypatch.setattr("shantytown.cli._raw_tracker", lambda args: pytest.fail("unconfigured tracker read"))
    guard.scan([("PR body", "utf8 r2cd")])


@pytest.mark.parametrize('visibility', ['public', 'private', 'internal'])
def test_existing_metadata_warns_without_blocking_clean_commits(repair, visibility):
    from shantytown import task_publication as pub
    rec, head, info, run, calls, remote, _ = repair
    info.update(title='Fix example-private123', body='example-private123\n' + 'a1' * 32)
    original = dict(info)
    def gh(path):
        return {'visibility': visibility} if path == 'repos/o/n' else info
    result = pub.publish(rec, head, gh=gh, git=run)
    assert result['verified']
    assert info == original
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head
    if visibility == 'public':
        assert result['warnings'] == [
            {'level': 'WARNING', 'field': 'PR title', 'class': 'configured-item-id'},
            {'level': 'WARNING', 'field': 'PR body', 'class': 'configured-item-id'},
            {'level': 'WARNING', 'field': 'PR body', 'class': 'digest'},
        ]
        assert 'example-private123' not in str(result)
        assert 'a1' * 32 not in str(result)
    else:
        assert 'warnings' not in result


def test_new_commit_item_still_refused_with_existing_metadata_hits(repair):
    from shantytown import ephemeral as eph, task_publication as pub
    rec, _, info, run, calls, _, _ = repair
    info['body'] = 'example-old123'
    assert git('-C', rec['workspace'], 'commit', '--allow-empty', '-m', 'fix: example-new123').returncode == 0
    head = git('-C', rec['workspace'], 'rev-parse', 'HEAD').stdout.strip()
    def gh(path):
        return {'visibility': 'public'} if path == 'repos/o/n' else info
    with pytest.raises(eph.Refused, match='commit .*configured-item-id'):
        pub.publish(rec, head, gh=gh, git=run)
    assert not any(c[2] == 'push' for c in calls)


@pytest.mark.parametrize('field', ['title', 'body'])
def test_job_authored_metadata_still_refused(candidate, monkeypatch, field):
    forge = Forge()
    def api(path, body=None):
        if path == f'repos/{REPO}':
            return {'id': 123, 'full_name': REPO, 'visibility': 'public'}
        return forge(path, body)
    monkeypatch.setattr(p, 'git', lambda *args: 'safe commit\0')
    title, body = ('fix: example-private123', 'Concrete change') if field == 'title' else (
        'fix: publish', 'example-private123')
    with pytest.raises(p.Refused, match='PR ' + field + ': configured-item-id'):
        p.run('unused', REPO, 'main', 'project-new', body, title, [], create=True, api=api)
    assert not forge.writes


@pytest.mark.parametrize('declared', [False, True])
@pytest.mark.parametrize('private,internal', [(False, False), (True, False), (False, True)])
def test_forgejo_visibility(publication_policy, private, internal, declared):
    # A LAN forge's "public" flag is estate-visible, not world-visible: only
    # a deployment declaration proves a Forgejo repository world-public.
    if declared:
        path = publication_policy / "shantytown.toml"
        path.write_text(path.read_text().replace(
            "[publication]\n", "[publication]\npublic_forgejo_repos = ['Owner/Repo']\n", 1))
    info = dict(full_name='owner/repo', private=private, internal=internal)
    public = declared and not (private or internal)
    assert guard.public_target(lambda path: info, 'owner/repo', forge='forgejo') is public


@pytest.mark.parametrize('declaration', ["public_forgejo_repos = 'owner/repo'",
                                         "public_forgejo_repos = ['owner']",
                                         "public_forgejo_repos = [42]"])
def test_forgejo_public_declaration_must_be_valid(publication_policy, declaration):
    (publication_policy / "shantytown.toml").write_text("[publication]\n" + declaration + "\n")
    info = dict(full_name='owner/repo', private=False, internal=False)
    with pytest.raises(guard.Refused, match='configuration unreadable'):
        guard.public_target(lambda path: info, 'owner/repo', forge='forgejo')


@pytest.mark.parametrize('forge', ['forgejo', 'github'])
def test_internal_forgejo_commit_with_tracker_id_publishes_but_public_github_refuses(repair, forge):
    # Before: a Forgejo repository whose private and internal flags were both
    # false was classified public, so a LAN repository's commit naming its own
    # tracker id was refused with configured-item-id and stranded unpublished.
    from shantytown import ephemeral as eph, task_publication as pub
    rec, _, info, git_run, calls, _, _ = repair
    assert git('-C', rec['workspace'], 'commit', '--allow-empty', '-m',
               'fix: close example-ticket123').returncode == 0
    head = git('-C', rec['workspace'], 'rev-parse', 'HEAD').stdout.strip()
    origin = 'https://git.example.test/o/n.git\n' if forge == FORGEJO else 'https://github.com/o/n.git\n'
    def run(*args):
        calls.append(args)
        if args[2:4] == ('remote', 'get-url'):
            return subprocess.CompletedProcess(args, 0, origin, '')
        return git(*args)
    if forge == FORGEJO:
        rec['forge'] = 'forgejo'
        visibility = dict(full_name='o/n', private=False, internal=False)
    else:
        visibility = dict(full_name='o/n', visibility='public')
    def api(path):
        return visibility if path == 'repos/o/n' else info
    if forge == FORGEJO:
        assert pub.publish(rec, head, gh=api, git=run)['verified']
    else:
        with pytest.raises(eph.Refused, match='configured-item-id'):
            pub.publish(rec, head, gh=api, git=run)
        assert not any(c[2] == 'push' for c in calls)


@pytest.mark.parametrize('visibility', ['forgejo-private', 'github-private', 'github-public'])
def test_added_digest_refuses_only_on_a_public_target(repair, visibility):
    # Before: a finished job's tree for a private Forgejo repository was refused
    # with "added lines: digest", although nobody outside the estate reads it.
    from shantytown import ephemeral as eph, task_publication as pub
    rec, _, info, git_run, calls, _, _ = repair
    ws = rec['workspace']
    Path(ws, 'pins.txt').write_text('value ' + 'ab' * 32 + '\n')
    assert git('-C', ws, 'add', 'pins.txt').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'chore: add pins').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    forgejo = visibility == 'forgejo-private'
    origin = 'https://git.example.test/o/n.git\n' if forgejo else 'https://github.com/o/n.git\n'
    def run(*args):
        calls.append(args)
        if args[2:4] == ('remote', 'get-url'):
            return subprocess.CompletedProcess(args, 0, origin, '')
        return git(*args)
    if forgejo:
        rec['forge'] = 'forgejo'
        answer = dict(full_name='o/n', private=True, internal=False)
    else:
        answer = dict(full_name='o/n', visibility=visibility.split('-')[1])
    def api(path):
        return answer if path == 'repos/o/n' else info
    if visibility == 'github-public':
        with pytest.raises(eph.Refused, match='added lines: digest'):
            pub.publish(rec, head, gh=api, git=run)
        assert not any(c[2] == 'push' for c in calls)
    else:
        assert pub.publish(rec, head, gh=api, git=run)['verified']


@pytest.mark.parametrize('info', [
    {}, dict(full_name='other/repo', private=False, internal=False),
    dict(full_name='owner/repo', private='false', internal=False),
    dict(full_name='owner/repo', private=False),
])
def test_forgejo_visibility_requires_explicit_identity_and_booleans(info):
    with pytest.raises(guard.Refused, match='visibility unreadable'):
        guard.public_target(lambda path: info, 'owner/repo', forge='forgejo')


@pytest.mark.parametrize('failure', ['merge-base', 'messages', 'patch', 'ambiguous'])
def test_unreadable_delta_refuses_without_details(failure):
    def read(*args):
        if args[0] == 'merge-base':
            if failure == 'ambiguous':
                return 'b' * 40 + '\n' + 'c' * 40
            if failure != 'merge-base':
                return 'b' * 40
        elif (failure == 'messages' and '--format=%B%x00' not in args
              or failure == 'patch' and '--patch' not in args):
            return ''
        raise RuntimeError('FAKE_PRIVATE diagnostic')
    with pytest.raises(guard.Refused, match='delta-unreadable') as error:
        guard.commits(read, 'b' * 40, 'a' * 40)
    assert 'FAKE_PRIVATE' not in str(error.value)


@pytest.mark.parametrize('action', ['remove', 'context', 'add-then-remove'])
def test_added_hunks_exclude_context_and_deletions_but_keep_intermediate_leaks(repair, action):
    rec, _, _, _, _, _, _ = repair
    ws = rec['workspace']
    from pathlib import Path
    source = Path(ws) / 'fixture'
    source.write_text('example-ticket123\nold\n')
    assert git('-C', ws, 'add', 'fixture').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'base fixture').returncode == 0
    base = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    source.write_text('new\n' if action == 'remove' else 'example-ticket123\nnew\n')
    assert git('-C', ws, 'commit', '-am', 'update fixture').returncode == 0
    if action == 'add-then-remove':
        source.write_text('example-ticket123\nexample-ticket456\n')
        assert git('-C', ws, 'commit', '-am', 'intermediate change').returncode == 0
        source.write_text('example-ticket123\nnew\n')
        assert git('-C', ws, 'commit', '-am', 'final change').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    def read(*args):
        result = git('-C', ws, *args)
        assert result.returncode == 0
        return result.stdout
    if action == 'add-then-remove':
        with pytest.raises(guard.Refused, match='added lines: configured-item-id'):
            guard.commits(read, base, head, item_exists=lambda _: False)
    else:
        guard.commits(read, base, head, item_exists=lambda _: False)


def test_hyphenated_fixture_does_not_read_tracker():
    text = "./fixtures/" + "named" + "-" + "sprites.pxl " + "utf" + "8" + "-" + "decoder"
    guard.scan([('added lines', text)],
               item_exists=lambda _: pytest.fail('ordinary compound is not an item'))


@pytest.mark.parametrize('leak', [False, True])
def test_binary_asset_and_workflow_checksum(repair, leak):
    from pathlib import Path
    rec, base, _, _, _, _, _ = repair
    ws = rec['workspace']
    workflow = Path(ws) / '.github/workflows/build.yml'
    workflow.parent.mkdir(parents=True)
    workflow.write_text('env:\n  TOOL_SHA256: "' + 'ab' * 32 + '"\n'
                        + ('  PRIVATE: ' + 'example' + '-' + 'ticket123\n' if leak else ''))
    (Path(ws) / 'sprite.png').write_bytes(b'\x89PNG\r\n\x1a\n\x00\xff\xfe')
    assert git('-C', ws, 'add', '.').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'fix: pin tool and add sprite').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    def read(*args):
        result = git('-C', ws, *args)
        assert result.returncode == 0
        return result.stdout
    if leak:
        with pytest.raises(guard.Refused, match='configured-item-id'):
            guard.commits(read, base, head, item_exists=lambda _: False)
    else:
        guard.commits(read, base, head, item_exists=lambda _: False)


@pytest.mark.parametrize('path,line,allowed', [
    ('.github/workflows/build.yml', '  SHA256: "{digest}"', True),
    ('.github/workflows/build.yaml', '  TOOL_SHA256="{digest}"', True),
    ('.github/workflows/build.yml', '  echo "{digest}  tool.tar.gz" | sha256sum -c -', True),
    ('.github/workflows/build.yml', '  SECRET: "{digest}"', False),
    ('config.yml', '  SHA256: "{digest}"', False),
    ('.github/workflows/build.yml', '  SHA256: "{digest}" # ' + 'cd' * 32, False),
])
def test_workflow_checksum_exception_is_narrow(path, line, allowed):
    patch = ('diff --git a/' + path + ' b/' + path + '\n+++ b/' + path
             + '\n@@ -0,0 +1 @@\n+' + line.format(digest='ab' * 32) + '\n')
    def read(*args):
        if args[0] == 'merge-base':
            return 'b' * 40
        return patch if '--patch' in args else 'fix: pin release\0'
    if allowed:
        guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)
    else:
        with pytest.raises(guard.Refused, match='digest'):
            guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)


def test_configured_digest_still_applies_to_workflow_checksum(publication_policy):
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("digest = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-digest'):
        guard.scan([('added lines', 'SHA256: ' + 'ab' * 32)], workflow_checksums=True)


@pytest.mark.parametrize("parts", [
    ("named", "sprites"), ("utf" + "8", "decoder"),
    ("other", "r" + "2" + "cd"), ("r" + "2" + "cd", "other"),
])
def test_unknown_prefix_never_reads_tracker(parts):
    guard.scan([("added lines", "-".join(parts))],
               item_exists=lambda _: pytest.fail("unexpected tracker read"))


def test_item_checker_resolves_the_store_root(publication_policy, monkeypatch):
    # root=None made the deployment unreadable, so every candidate refused.
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.tracker_result import ItemNotFound
    roots = []
    def raw(args):
        roots.append(args.root)
        return SimpleNamespace(get=lambda identifier: (_ for _ in ()).throw(ItemNotFound('absent')))
    monkeypatch.setattr(cli, '_raw_tracker', raw)
    assert guard.item_checker()('absent') is False
    assert roots == [publication_policy]


COMPATIBILITY_LINES = ['          tambo plan --profile kg --intent "$GITHUB_WORKSPACE/examples/caboodle-intent.toml" --output bootstrap-plan.toml', '          cat "$GITHUB_WORKSPACE/tests/fixtures/yupana-guard.toml" >> caboodle-plan.toml']


@pytest.mark.parametrize('fault', [None, 'wrong-count', 'wrong-path', 'wrong-version', 'token', 'key', 'opaque', 'duplicate'])
def test_committed_inventory_requires_schema_and_source_proof(repair, fault):
    import hashlib
    import json
    from pathlib import Path
    rec, base, _, _, _, _, _ = repair
    ws = rec['workspace']
    path = Path(ws) / guard._INVENTORY
    path.parent.mkdir(parents=True)
    lines = COMPATIBILITY_LINES
    source = Path(ws) / 'contract.yml'
    source.write_text('\n'.join(lines) + '\n')
    counts = {hashlib.sha256(line.encode()).hexdigest(): 1 for line in lines}
    document = dict(version=1, files={'contract.yml': dict(reason='Compatibility contract', lines=counts)})
    if fault == 'wrong-count':
        counts[next(iter(counts))] = 2
    if fault == 'wrong-version':
        document['version'] = 2
    if fault == 'token':
        document['token'] = 'gh' + 'p_' + 'A' * 30
    if fault == 'key':
        document['key'] = '-----BEGIN ' + 'PRIVATE KEY-----'
    if fault == 'opaque':
        document['secret'] = 'ab' * 32
    encoded = json.dumps(document, indent=2)
    if fault == 'duplicate':
        encoded = encoded.replace('"version": 1', '"version": 1, "version": 1')
    if fault == 'wrong-path':
        path = path.with_name('other.json')
    path.write_text(encoded + '\n')
    assert git('-C', ws, 'add', '.').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'fix: refresh compatibility contracts').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    def read(*args):
        result = git('-C', ws, *args)
        assert result.returncode == 0
        return result.stdout
    if fault:
        with pytest.raises(guard.Refused):
            guard.commits(read, base, head, item_exists=lambda _: False)
    else:
        guard.commits(read, base, head, item_exists=lambda _: False)


@pytest.mark.parametrize('public', [False, True])
@pytest.mark.parametrize('secret', ['token', 'private-key', 'digest', 'configured'])
def test_secret_controls_apply_at_every_visibility(publication_policy, public, secret):
    values = {'token': 'gh' + 'p_' + 'A' * 30,
              'private-key': '-----BEGIN ' + 'PRIVATE KEY-----',
              'digest': 'ab' * 32, 'configured': 'synthetic-sensitive-value'}
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("credential = 'synthetic-sensitive-value'\n")
    if secret in ('configured', 'digest') and not public:
        # Configured classes and opaque digests are private only from public
        # view; internal targets skip them. Built-in credential classes are
        # the cross-target guard.
        guard.scan([('added lines', values[secret])], public=public)
        return
    with pytest.raises(guard.Refused):
        guard.scan([('added lines', values[secret])], public=public)


def test_digest_exception_preserves_overlapping_denylist(publication_policy):
    digest = 'ab' * 32
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("credential = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-credential'):
        guard.scan([('added lines', '"' + digest + '": 1')], content_digests={digest})


@pytest.mark.parametrize('visibility', ['public', 'private', 'internal'])
@pytest.mark.parametrize('payload', ['tracker', 'secret'])
def test_direct_update_visibility_and_secret_matrix(repair, visibility, payload):
    from shantytown import ephemeral as eph, task_publication as pub
    rec, _, info, run, calls, _, _ = repair
    message = 'fix: ' + ('example-ticket123' if payload == 'tracker' else 'gh' + 'p_' + 'A' * 30)
    assert git('-C', rec['workspace'], 'commit', '--allow-empty', '-m', message).returncode == 0
    head = git('-C', rec['workspace'], 'rev-parse', 'HEAD').stdout.strip()
    def api(path):
        return dict(full_name=rec['repo'], visibility=visibility) if path == 'repos/o/n' else info
    if payload == 'secret' or visibility == 'public':
        with pytest.raises(eph.Refused):
            pub.publish(rec, head, gh=api, git=run)
        assert not any(c[2] == 'push' for c in calls)
    else:
        assert pub.publish(rec, head, gh=api, git=run)['verified']


@pytest.mark.parametrize('private_change', [False, True])
def test_unpublished_branch_scans_fresh_remote_base(repair, monkeypatch, private_change):
    rec, _, _, run, calls, remote, base = repair
    ws = rec['workspace']
    # Published history contains a token, but the local main still predates it.
    assert git('-C', ws, 'switch', 'feature/fix').returncode == 0
    assert git('-C', ws, 'commit', '--allow-empty', '-m', 'example-old123').returncode == 0
    published = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    assert git('-C', ws, 'push', 'origin', 'HEAD:main').returncode == 0
    assert git('-C', ws, 'switch', '-c', 'new-work').returncode == 0
    (Path(ws) / 'change').write_text('new work\n')
    assert git('-C', ws, 'add', 'change').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'example-new123' if private_change else 'Clean change').returncode == 0
    assert git('-C', ws, 'rev-parse', 'main').stdout.strip() == base
    def local_git(checkout, *args):
        result = run('-C', checkout, *args)
        if result.returncode:
            raise p.Refused('Git failed: ' + args[0])
        return result.stdout.strip() if args[0] not in ('log', 'show') else result.stdout
    monkeypatch.setattr(p, 'git', local_git)
    attempts = []
    def candidate(*args):
        attempts.append(True)
        if len(attempts) == 1:
            raise p.MissingBranch('new-work')
        raise RuntimeError('publication passed')
    monkeypatch.setattr(p, 'candidate', candidate)
    monkeypatch.setattr(guard, 'check_push', lambda *a, **kw: None)
    def api(path, body=None):
        return {'id': 123, 'full_name': 'o/n', 'visibility': 'public'}
    expected, message = (p.Refused, 'item-id') if private_change else (RuntimeError, 'publication passed')
    with pytest.raises(expected, match=message):
        p.run(ws, 'o/n', 'main', '', 'Concrete change', 'fix: refresh base', [], create=True, api=api)
    pushes = [c for c in calls if c[2] == 'push']
    assert bool(pushes) is not private_change
    assert git('-C', ws, 'rev-parse', 'FETCH_HEAD').stdout.strip() == published


def _added(path, line):
    patch = ('diff --git a/' + path + ' b/' + path + '\n+++ b/' + path
             + '\n@@ -0,0 +1 @@\n+' + line + '\n')
    def read(*args):
        if args[0] == 'merge-base':
            return 'b' * 40
        return patch if '--patch' in args else 'test: add shared vectors\0'
    return read


VECTOR = '    "expected": "' + hashlib.sha256(b'abc').hexdigest() + '",'


@pytest.mark.parametrize('path', ['tests/vectors.json', 'crates/core/tests/vectors.rs',
                                  'tests/data/sha256.txt'])
def test_sha256_vector_under_tests_is_admitted(path):
    guard.commits(_added(path, VECTOR), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('path', ['shantytown/vectors.py', 'tests.py', 'docs/tests.md',
                                  'contests/vectors.json', 'tests', '../tests/vectors.json'])
def test_same_vector_outside_tests_is_refused(path):
    with pytest.raises(guard.Refused, match='added lines: digest at'):
        guard.commits(_added(path, VECTOR), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('line,kind', [
    ('token = "' + 'q' * 24 + '"', 'token'),
    ('-----BEGIN ' + 'PRIVATE KEY-----', 'private-key'),
    ('host = "node.example.test"', 'configured-internal-host'),
])
def test_other_classes_under_tests_still_refused(line, kind):
    with pytest.raises(guard.Refused, match=kind + ' at'):
        guard.commits(_added('tests/vectors.py', line), 'b' * 40, 'a' * 40,
                      item_exists=lambda _: False)


def test_configured_digest_class_still_refuses_vector_under_tests(publication_policy):
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("digest = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-digest at'):
        guard.commits(_added('tests/vectors.json', VECTOR), 'b' * 40, 'a' * 40,
                      item_exists=lambda _: False)


def test_vector_in_commit_message_still_refused():
    read = _added('tests/vectors.json', VECTOR)
    def message(*args):
        return 'test: vector ' + 'ab' * 32 + '\0' if args[0] == 'log' and '--patch' not in args else read(*args)
    with pytest.raises(guard.Refused, match='commit 1: digest at'):
        guard.commits(message, 'b' * 40, 'a' * 40, item_exists=lambda _: False)


_DEPLOYED_KINDS = {
    'tracker-id': ('example-private123', r'\bexample-[a-z0-9]+\b'),
    'internal-host': ('node.example.test', r'\b[a-z0-9.-]+\.example\.test\b'),
    'fleet-path': ('/fleet/example/repo', r'/fleet/example(?=/|\b)'),
    'host-name': ('saturnine', r'\bsaturnine\b'),
    # A class name no code knows about: the guard must not depend on a list.
    'brand-new-kind': ('zq-unlisted-zq', r'zq-unlisted-zq'),
}


@pytest.fixture
def deployed_denylist(publication_policy):
    (publication_policy / "shantytown.toml").write_text(
        "[publication.denylist]\n" + "".join(
            f"{kind} = '{pattern}'\n" for kind, (_, pattern) in _DEPLOYED_KINDS.items()))
    return publication_policy


@pytest.mark.parametrize('kind', sorted(_DEPLOYED_KINDS))
def test_internal_target_skips_every_configured_kind(deployed_denylist, kind):
    text = 'safe\n' + _DEPLOYED_KINDS[kind][0]
    assert guard.findings([('PR body', text)], public=False) == []
    guard.scan([('PR body', text)], public=False)


@pytest.mark.parametrize('kind', sorted(_DEPLOYED_KINDS))
def test_public_target_refuses_every_configured_kind(deployed_denylist, kind):
    text = 'safe\n' + _DEPLOYED_KINDS[kind][0]
    with pytest.raises(guard.Refused) as error:
        guard.scan([('PR body', text)], public=True)
    assert 'configured-' + kind + ' at 2:1' in str(error.value)
    assert _DEPLOYED_KINDS[kind][0] not in str(error.value)


@pytest.mark.parametrize('text,kind', [
    ('ghp_' + 'A1b2' * 9, 'token'),
    ('-----BEGIN ' + 'OPENSSH PRIVATE KEY-----', 'private-key'),
])
def test_internal_target_still_refuses_credential_classes(deployed_denylist, text, kind):
    with pytest.raises(guard.Refused) as error:
        guard.scan([('PR body', 'safe\n' + text)], public=False)
    assert kind + ' at 2:1' in str(error.value)
    assert text not in str(error.value)


def test_opaque_digest_refuses_only_on_public_target(deployed_denylist):
    text = 'safe\n' + 'a1' * 32
    assert guard.findings([('PR body', text)], public=False) == []
    with pytest.raises(guard.Refused, match='digest at 2:1'):
        guard.scan([('PR body', text)], public=True)


LOCK_SUM = hashlib.sha256(b'crate').hexdigest()
LOCK_LINE = 'checksum = "' + LOCK_SUM + '"'


@pytest.mark.parametrize('path', ['Cargo.lock', 'crates/core/Cargo.lock', 'a/b/c/Cargo.lock'])
def test_cargo_lock_checksum_line_is_admitted(path):
    guard.commits(_added(path, LOCK_LINE), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('path', ['Cargo.toml', 'crates/core/Cargo.toml', 'Cargo.lock.bak',
                                  'NotCargo.lock', 'docs/lock.md', 'Cargo.lock/x',
                                  '../Cargo.lock'])
def test_cargo_lock_checksum_line_elsewhere_is_refused(path):
    with pytest.raises(guard.Refused, match='added lines: digest at'):
        guard.commits(_added(path, LOCK_LINE), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('line', [
    'foo = "' + LOCK_SUM + '"',
    ' checksum = "' + LOCK_SUM + '"',
    'checksum = "' + LOCK_SUM + '" ',
    'checksum = "' + LOCK_SUM.upper() + '"',
    'checksum = ' + LOCK_SUM,
    'checksum = "' + LOCK_SUM + '" # ' + LOCK_SUM,
    'checksum="' + LOCK_SUM + '"',
    LOCK_SUM,
])
def test_other_line_shapes_in_cargo_lock_are_refused(line):
    with pytest.raises(guard.Refused, match='added lines: digest at'):
        guard.commits(_added('Cargo.lock', line), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('line,kind', [
    ('token = "' + 'q' * 24 + '"', 'token'),
    ('-----BEGIN ' + 'PRIVATE KEY-----', 'private-key'),
    ('source = "node.example.test"', 'configured-internal-host'),
])
def test_other_classes_in_cargo_lock_still_refused(line, kind):
    with pytest.raises(guard.Refused, match=kind + ' at'):
        guard.commits(_added('Cargo.lock', line), 'b' * 40, 'a' * 40,
                      item_exists=lambda _: False)


def test_configured_digest_class_still_refuses_cargo_lock_checksum(publication_policy):
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("digest = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-digest at'):
        guard.commits(_added('Cargo.lock', LOCK_LINE), 'b' * 40, 'a' * 40,
                      item_exists=lambda _: False)


def test_cargo_lock_checksum_in_commit_message_still_refused():
    read = _added('Cargo.lock', LOCK_LINE)
    def message(*args):
        return 'chore: ' + LOCK_LINE + '\0' if args[0] == 'log' and '--patch' not in args else read(*args)
    with pytest.raises(guard.Refused, match='commit 1: digest at'):
        guard.commits(message, 'b' * 40, 'a' * 40, item_exists=lambda _: False)


# --- uv.lock / poetry.lock hash fields (aegis-n27d.8.2 G2) ----------------------

UV_LINE = ('    { url = "https://files.pythonhosted.org/packages/pkg-1.0-py3-none-any.whl", hash = "sha256:'
           + LOCK_SUM + '", size = 25335 },')
POETRY_LINE = '    {file = "pkg-1.0.tar.gz", hash = "sha256:' + LOCK_SUM + '"},'


@pytest.mark.parametrize('path,line', [
    ('uv.lock', UV_LINE), ('tools/uv.lock', UV_LINE),
    ('poetry.lock', POETRY_LINE), ('svc/poetry.lock', POETRY_LINE),
    ('uv.lock', 'sdist = { url = "u", hash = "sha256:' + LOCK_SUM + '", size = 1 }'),
])
def test_lockfile_hash_fields_are_admitted(path, line):
    guard.commits(_added(path, line), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


@pytest.mark.parametrize('path,line', [
    ('pyproject.toml', UV_LINE),                                   # not a lockfile
    ('uv.lock.bak', UV_LINE), ('../uv.lock', UV_LINE),
    ('uv.lock', 'note = "' + LOCK_SUM + '"'),                      # not a hash field
    ('uv.lock', 'hash = "sha512:' + LOCK_SUM + '"'),               # not the sha256 field shape
    ('uv.lock', 'hash = "sha256:' + LOCK_SUM + '" # ' + LOCK_SUM),  # a second, bare digest
    ('poetry.lock', 'checksum = "' + LOCK_SUM + '"'),              # Cargo shape, other file
])
def test_other_digests_in_lockfiles_still_refuse(path, line):
    with pytest.raises(guard.Refused, match='added lines: digest at'):
        guard.commits(_added(path, line), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


def test_other_classes_in_uv_lock_still_refuse():
    with pytest.raises(guard.Refused, match='token at'):
        guard.commits(_added('uv.lock', 'token = "' + 'q' * 24 + '"'), 'b' * 40, 'a' * 40,
                      item_exists=lambda _: False)


def test_configured_digest_class_still_refuses_uv_lock_hash(publication_policy):
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("digest = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-digest at'):
        guard.commits(_added('uv.lock', UV_LINE), 'b' * 40, 'a' * 40, item_exists=lambda _: False)


def test_artifact_checksum_context_cannot_cross_hunks():
    patch = ('diff --git a/pins.yaml b/pins.yaml\n+++ b/pins.yaml\n'
             '@@ -1 +1 @@\n+file: tool.tar.gz\n'
             '@@ -20 +20 @@\n+sha256: ' + 'ab' * 32 + '\n')
    def read(*args):
        if args[0] == 'merge-base':
            return 'b' * 40
        return patch if '--patch' in args else 'fix: pin release\0'
    with pytest.raises(guard.Refused, match='digest'):
        guard.commits(read, 'b' * 40, 'a' * 40, item_exists=lambda _: False)


def test_artifact_checksum_exception_keeps_metadata_and_denylist(publication_policy):
    text = 'file: tool.tar.gz\nsha256: ' + 'ab' * 32
    with pytest.raises(guard.Refused, match='digest'):
        guard.scan([('PR body', text)])
    with (publication_policy / 'shantytown.toml').open('a') as stream:
        stream.write("digest = '[a-f0-9]{64}'\n")
    with pytest.raises(guard.Refused, match='configured-digest'):
        guard.scan([('added lines', text)], release_checksums=True)


@pytest.mark.parametrize('line', [
    'brief_static_artifact_src: /srv/artifacts/tool-dist.tar.gz\nbrief_static_artifact_sha256: HASH',
    'release_sha: HASH',
    '"release_digest": "HASH",',
    "release_sha256 = 'HASH'",
    '"template": "SELECT ?p WHERE { <http://example.org/ontology/owned-work-head-HASH> a ex:Fact ; ex:source \\"urn:example:owned-work:HASH\\" }"',
    '<custom:artifact-HASH>',
    '<urn:example:object:HASH>',
])
def test_named_pins_and_content_addressed_iris(line):
    assert guard.findings([('added lines', line.replace('HASH', 'a' * 64))],
                          release_checksums=True, item_exists=lambda _: False) == []


@pytest.mark.parametrize('line', [
    'The digest is HASH', 'token: HASH', 'api_key = "HASH"',
    'Authorization: Bearer HASH', 'secret_sha256: HASH', 'auth_digest: HASH',
    'credential_sha: HASH', 'file: tool.tar.gz\nauth_sha256: HASH',
    'key_sha256: HASH', 'password_digest: HASH', 'mytoken_sha256: HASH',
    '<http://example.org/has space/HASH>', 'plain-prefix-HASH',
    'https://hooks.example.org/services/HASH', '<https://example.org/hook/HASH>',
    'https://example.org/artifacts/HASH', '<custom:artifact/HASH>',
    'https://example.org/x?token=HASH',
])
def test_named_pin_exceptions_keep_sensitive_values_refused(line):
    assert guard.findings([('added lines', line.replace('HASH', 'a' * 64))],
                          release_checksums=True, item_exists=lambda _: False)


def test_bare_python_checksum_assertion_under_tests():
    line = "                         '" + 'a' * 64 + "')"
    guard.commits(_added('tests/test_pins.py', line), 'b' * 40, 'a' * 40,
                  item_exists=lambda _: False)


class BatchTracker:
    """A native tracker: one batched presence read, exact reads only on demand."""

    def __init__(self, present=("example-r2cd",), fail=False):
        self.present, self.fail = set(present), fail
        self.batches, self.exact = [], []

    def present_ids(self, identifiers):
        self.batches.append(sorted(identifiers))
        if self.fail:
            raise TimeoutError("batch unavailable")
        return self.present & set(identifiers)

    def defer_read(self, identifier):
        from types import SimpleNamespace
        from shantytown.tracker_result import ItemNotFound
        self.exact.append(identifier)
        if identifier in self.present:
            return SimpleNamespace(id=identifier)
        raise ItemNotFound("exact item absent")

    get = defer_read


@pytest.fixture
def batch_tracker(monkeypatch):
    from shantytown import cli
    tracker = BatchTracker()
    built = []
    monkeypatch.setattr(cli, "_raw_tracker", lambda args: built.append(1) or tracker)
    tracker.built = built
    return tracker


TOKENS = "Support utf8, ipv4, ipv6, sha1, md5s, h264, arm7, x509 and r2cd"


def test_one_batched_read_settles_every_absent_candidate(batch_tracker):
    with pytest.raises(guard.Refused, match="item-id at"):
        guard.scan([("PR title", "fix utf8"), ("PR body", TOKENS)])
    assert len(batch_tracker.batches) == 1 and len(batch_tracker.batches[0]) == 9
    # Only the present candidate takes the exact identity read.
    assert batch_tracker.exact == ["example-r2cd"]
    assert len(batch_tracker.built) == 1


def test_batched_and_exact_guards_find_the_same_items(batch_tracker, token_tracker):
    exact_only = guard.findings([("PR body", TOKENS)], item_exists=lambda t: t == "r2cd")
    assert guard.findings([("PR body", TOKENS)]) == exact_only != []


def test_a_failed_batch_leaves_each_token_to_its_exact_read(monkeypatch):
    from shantytown import cli
    tracker = BatchTracker(fail=True)
    monkeypatch.setattr(cli, "_raw_tracker", lambda args: tracker)
    with pytest.raises(guard.Refused, match="item-id at"):
        guard.scan([("PR body", TOKENS)])
    assert len(tracker.batches) == 1 and len(tracker.exact) == 9


def test_a_tracker_without_a_native_batch_reads_each_token(monkeypatch):
    from shantytown import cli
    tracker = BatchTracker(present=())
    tracker.present_ids = lambda identifiers: None      # legacy store: no batch
    monkeypatch.setattr(cli, "_raw_tracker", lambda args: tracker)
    guard.scan([("PR body", "utf8 x509")])
    assert sorted(tracker.exact) == ["example-utf8", "example-x509"]


def test_commit_range_is_settled_in_one_batch(batch_tracker):
    patch = "\n".join(["a" * 40, "diff --git a/x b/x", "+++ b/x", "@@ -0,0 +1,2 @@",
                       "+utf8 sha1", "+x509", "diff --git a/y b/y", "+++ b/y",
                       "@@ -0,0 +1 @@", "+h264 arm7"])

    def read(*args):
        if args[0] == "merge-base":
            return "b" * 40
        return "fix ipv4\0" if "--format=%B%x00" in args else patch
    guard.commits(read, "b" * 40, "a" * 40)
    assert len(batch_tracker.batches) == 1
    assert batch_tracker.batches[0] == sorted(
        "example-" + t for t in ("ipv4", "utf8", "sha1", "x509", "h264", "arm7"))
    assert batch_tracker.exact == []


def test_commit_lint_is_worktree_scoped_and_reads_the_index(tmp_path, publication_policy, monkeypatch):
    from shantytown import job_commit
    monkeypatch.setenv("SHANTY_ROOT", str(publication_policy))
    shared, job = tmp_path / "shared", tmp_path / "job"
    assert git("init", "-q", shared).returncode == 0
    for key, value in (("user.name", "Example"), ("user.email", "test@example.org")):
        assert git("-C", shared, "config", key, value).returncode == 0
    assert git("-C", shared, "commit", "--allow-empty", "-m", "base").returncode == 0
    assert git("-C", shared, "worktree", "add", "-b", "repair", job).returncode == 0
    assert job_commit.install(job, public=True) == "installed"
    assert job_commit.install(job, public=True) == "installed"

    def commit(ws, message):
        return git("-C", ws, "commit", "--allow-empty", "-m", message)

    private = "node.example.test"
    assert commit(shared, private).returncode == 0
    result = commit(job, private)
    assert result.returncode and "internal-host" in result.stderr and private not in result.stderr
    source = job / "source"
    source.write_text("# " + private + "\n")
    assert git("-C", job, "add", "source").returncode == 0
    source.write_text("clean\n")
    result = commit(job, "fix: repair")
    assert result.returncode and "internal-host" in result.stderr and private not in result.stderr
    assert git("-C", job, "add", "source").returncode == 0
    result = commit(job, "fix: repair")
    assert result.returncode == 0, result.stderr


def test_commit_lint_judges_a_merge_by_its_own_additions(tmp_path, publication_policy, monkeypatch):
    from shantytown import job_commit
    monkeypatch.setenv("SHANTY_ROOT", str(publication_policy))
    shared, job = tmp_path / "shared", tmp_path / "job"
    assert git("init", "-q", shared).returncode == 0
    for key, value in (("user.name", "Example"), ("user.email", "test@example.org")):
        assert git("-C", shared, "config", key, value).returncode == 0
    assert git("-C", shared, "commit", "--allow-empty", "-m", "base").returncode == 0
    main = git("-C", shared, "branch", "--show-current").stdout.strip()
    assert git("-C", shared, "worktree", "add", "-b", "repair", job).returncode == 0
    assert job_commit.install(job, public=True) == "installed"
    (job / "own").write_text("clean\n")
    assert git("-C", job, "add", "own").returncode == 0
    assert git("-C", job, "commit", "-m", "fix: own work").returncode == 0

    def upstream(name, text):
        (shared / name).write_text(text)
        assert git("-C", shared, "add", name).returncode == 0
        assert git("-C", shared, "commit", "-m", "upstream").returncode == 0

    private = "node.example.test"
    # Main's history already carries the token: merging it forward adds nothing.
    upstream("CHANGELOG.md", "intro\n* fixed on " + private + "\n")
    result = git("-C", job, "merge", "--no-edit", main)
    assert result.returncode == 0, result.stderr
    assert git("-C", job, "rev-parse", "HEAD^2").returncode == 0

    # A line the merge itself introduces is the job's own and still refuses.
    upstream("CHANGELOG.md", "intro\n* fixed on " + private + "\n* more\n")
    assert git("-C", job, "merge", "--no-commit", "--no-ff", main).returncode == 0
    (job / "CHANGELOG.md").write_text("intro\n* fixed on " + private + "\n* more\nsee " + private + "\n")
    assert git("-C", job, "add", "CHANGELOG.md").returncode == 0
    result = git("-C", job, "commit", "--no-edit")
    assert result.returncode and "internal-host at 1:5" in result.stderr and private not in result.stderr
    (job / "CHANGELOG.md").write_text("intro\n* fixed on " + private + "\n* more\n")
    assert git("-C", job, "add", "CHANGELOG.md").returncode == 0
    result = git("-C", job, "commit", "--no-edit")
    assert result.returncode == 0, result.stderr


def test_foreign_commit_hook_is_preserved(tmp_path):
    from shantytown import job_commit
    shared, job = tmp_path / "shared", tmp_path / "job"
    assert git("init", "-q", shared).returncode == 0
    assert git("-C", shared, "-c", "user.name=Example", "-c", "user.email=test@example.org",
               "commit", "--allow-empty", "-m", "base").returncode == 0
    assert git("-C", shared, "worktree", "add", "-b", "repair", job).returncode == 0
    hook = shared / ".git/hooks/commit-msg"
    hook.write_text("foreign")
    assert "preserved" in job_commit.install(job, public=True)
    assert hook.read_text() == "foreign"


def test_present_candidate_still_requires_exact_identity(batch_tracker, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(batch_tracker, "defer_read", lambda identifier: SimpleNamespace(id="other"))
    with pytest.raises(guard.Refused, match="tracker unreadable"):
        guard.scan([("PR body", TOKENS)])


def test_bound_forgejo_read_refuses_without_disclosing_target(monkeypatch, publication_policy):
    from shantytown import cli, ephemeral, spawn_preflight

    monkeypatch.setenv("SHANTY_FORGE_URL", "https://forge.example.test")
    monkeypatch.setattr(p, "github", lambda path: pytest.fail("unexpected GitHub read"))
    calls = []

    def missing(self, path):
        calls.append(path)
        raise p.ForgejoError("GET", path, 1, 404, "private credential detail")

    monkeypatch.setattr(p.ForgejoAPI, "__call__", missing)
    req = ephemeral.Request("task", "it-1", repo="owner/hidden", forge="forgejo")
    api = cli._publication_api({"forge": req.forge})
    with pytest.raises(guard.Refused) as error:
        guard.public_target(api, req.repo, forge=req.forge)
    reason = "target unreadable by publication credential (forgejo, HTTP 404)"
    assert str(error.value) == "publication refused: " + reason
    assert error.value.__suppress_context__
    assert spawn_preflight.publication_readiness(req, api=api, root=publication_policy) == (
        "", reason + " (publication readiness UNKNOWN)")
    assert calls == ["repos/owner/hidden"] * 2


@pytest.mark.parametrize("forge", ["github", "forgejo", "invalid"])
def test_forge_mismatch_refuses_before_repository_read(monkeypatch, forge):
    def unexpected(*args):
        pytest.fail("repository disclosed to mismatched client")

    monkeypatch.setattr(p, "github", unexpected)
    monkeypatch.setattr(p.ForgejoAPI, "__call__", unexpected)
    api = p.ForgejoAPI("forge.example.test", environ={}) if forge == GITHUB else p.github
    with pytest.raises(guard.Refused, match="target forge mismatch"):
        guard.public_target(api, "owner/hidden", forge=forge)


_SCRIPT_LOCK = """version = 1
revision = 3
requires-python = ">=3.12"

[manifest]
requirements = [{ name = "demo" }]

[[package]]
name = "demo"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/demo-1.0.tar.gz", hash = "sha256:SUM", size = 1 }
wheels = [
    { url = "https://files.pythonhosted.org/packages/demo-1.0-py3-none-any.whl", hash = "sha256:SUM", size = 2, upload-time = "2024-01-01T00:00:00Z" },
]
""".replace("SUM", LOCK_SUM)


@pytest.fixture
def script_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "item_checker", lambda: lambda _: False)
    def read(*args):
        return p.git(tmp_path, *args)

    read("init", "-q")
    read("config", "user.name", "Author")
    read("config", "user.email", "author@example.org")
    read("commit", "--allow-empty", "-qm", "base")
    folder = tmp_path / "tools"
    folder.mkdir()
    script = folder / "demo.py"
    lock = folder / "demo.py.lock"
    script.touch()
    lock.write_text(_SCRIPT_LOCK)

    def check(stage):
        if stage:
            guard.staged(read, "lock", public=True)
        else:
            base = read("rev-parse", "HEAD")
            read("commit", "-qm", "lock")
            guard.commits(read, base, read("rev-parse", "HEAD"))

    return read, script, lock, check


@pytest.mark.parametrize("stage", [True, False])
@pytest.mark.parametrize("name,version,size,duplicate", [
    ("demo", "1.0", 1, True),
    ("demo", "1.0", 7, True),
    ("demo", "0!01.0.0", 1, True),
    ("other", "1.0", 1, False),
    ("demo", "1.1", 1, False),
    ("demo", "1!1.0", 1, False),
    ("demo", "1.0rc1", 1, False),
])
def test_script_lock_package_identity(script_repo, stage, name, version, size, duplicate):
    read, _, lock, check = script_repo
    package = _SCRIPT_LOCK[_SCRIPT_LOCK.index("[[package]]"):]
    second = package.replace("demo", name).replace("1.0", version)
    lock.write_text(_SCRIPT_LOCK + second.replace("size = 1", f"size = {size}"))
    read("add", ".")
    if duplicate:
        with pytest.raises(guard.Refused):
            check(stage)
    else:
        check(stage)


@pytest.mark.parametrize("stage", [True, False])
@pytest.mark.parametrize("field", ["dependencies", "optional-dependencies.html"])
@pytest.mark.parametrize("targets", [0, 1, 2])
def test_script_lock_dependency_resolution(script_repo, stage, field, targets):
    read, _, lock, check = script_repo
    package = _SCRIPT_LOCK[_SCRIPT_LOCK.index("[[package]]"):]
    target = package.replace("demo", "other")
    content = _SCRIPT_LOCK + f'{field} = [{{ name = "other" }}]\n'
    if targets:
        content += target
    if targets == 2:
        content += target.replace("1.0", "1.1")
    lock.write_text(content)
    read("add", ".")
    if targets == 1:
        check(stage)
    else:
        with pytest.raises(guard.Refused):
            check(stage)


@pytest.mark.parametrize("stage", [True, False])
@pytest.mark.parametrize("change", ["identical", "size", "hash", "time", "distinct"])
def test_script_lock_wheel_urls(script_repo, stage, change):
    read, _, lock, check = script_repo
    wheel = next(line for line in _SCRIPT_LOCK.splitlines() if ".whl" in line)
    second = {
        "identical": wheel,
        "size": wheel.replace("size = 2", "size = 7"),
        "hash": wheel.replace(LOCK_SUM, "b" * 64),
        "time": wheel.replace("2024-", "2025-"),
        "distinct": wheel.replace("py3-none", "py2.py3-none"),
    }[change]
    lock.write_text(_SCRIPT_LOCK.replace(wheel, wheel + "\n" + second))
    read("add", ".")
    if change == "distinct":
        check(stage)
    else:
        with pytest.raises(guard.Refused):
            check(stage)


@pytest.mark.parametrize("stage", [True, False])
@pytest.mark.parametrize("field", ["dependencies", "optional-dependencies.html"])
@pytest.mark.parametrize("case", ["duplicate", "different-extra", "self", "undeclared-extra"])
def test_script_lock_edge_forms(script_repo, stage, field, case):
    read, _, lock, check = script_repo
    other = _SCRIPT_LOCK[_SCRIPT_LOCK.index("[[package]]"):].replace("demo", "other")
    edge = '{ name = "other" }'
    extra = '{ name = "other", extra = ["html"] }'
    entries = {
        "duplicate": f"{edge}, {edge}",
        "different-extra": f"{edge}, {extra}",
        "self": '{ name = "demo" }',
        "undeclared-extra": extra,
    }[case]
    lock.write_text(_SCRIPT_LOCK + f"{field} = [{entries}]\n" + other)
    read("add", ".")
    if case in ("self", "undeclared-extra"):
        check(stage)
    else:
        with pytest.raises(guard.Refused):
            check(stage)


@pytest.mark.parametrize("stage", [True, False])
def test_script_lock_manifest_is_unresolved(script_repo, stage):
    read, _, lock, check = script_repo
    lock.write_text(_SCRIPT_LOCK.replace(
        '{ name = "demo" }', """{ name = "other", marker = "python_version < '3.10'" }"""
    ))
    read("add", ".")
    check(stage)


def test_script_lock_equivalent_version_suffixes():
    version = guard._script_version_key
    assert version("1!2.0rc01.post02.dev03") == version("01!2rc1.post2.dev3")
    assert version("1.0.post0") != version("1.0.dev0")


@pytest.mark.parametrize("requires,version", [
    (">=3.12", "1.0"),
    ("~=3.11, !=3.12.*, <4", "1!2.0rc1.post2.dev3"),
])
def test_script_lock_public_artifacts(script_repo, requires, version):
    read, script, lock, check = script_repo
    lock.write_text(_SCRIPT_LOCK.replace(">=3.12", requires).replace("1.0", version))
    read("add", ".")
    check(True)
    check(False)
    script.unlink()
    lock.write_text("unrelated working tree")
    guard.commits(read, read("rev-parse", "HEAD^"), read("rev-parse", "HEAD"))


@pytest.mark.parametrize("timestamp", ["2024-02-29T23:59:59.123Z", "2024-02-29T23:59:59.999Z"])
def test_script_lock_normalized_artifacts(script_repo, timestamp):
    read, _, lock, check = script_repo
    content = _SCRIPT_LOCK.replace('"demo"', '"demo-lib"').replace("demo-1.0", "demo_lib-1.0")
    content = content.replace("py3-none-any", "cp310-abi3-manylinux1_i686.manylinux2014_i686")
    content = content.replace("size = 1", "size = 0").replace("size = 2", "size = 9223372036854775807")
    lock.write_text(content.replace("2024-01-01T00:00:00Z", timestamp))
    read("add", ".")
    check(True)
    check(False)


@pytest.mark.parametrize("location", ["manifest", "dependencies", "optional"])
@pytest.mark.parametrize("entry,valid", [
    ('name = "demo", specifier = ">>>"', False),
    ('name = "demo", marker = "!"', False),
    ('name = "!"', False),
    ('name = "demo", extra = ["html", "!"]', False),
    ('name = "demo", extra = []', False),
    ('name = "demo", extra = ["html"]', True),
    ('name = "demo", marker = "python_full_version >= \'3.12\'"', True),
    ('name = "demo", marker = "python_full_version >= \'3..2\'"', False),
    ('name = "demo", marker = "unknown == \'3.12\'"', False),
])
@pytest.mark.parametrize("stage", [True, False])
def test_script_lock_requirements(script_repo, location, entry, valid, stage):
    read, _, lock, check = script_repo
    requirement = "{ " + entry + " }"
    if location == "manifest":
        content = _SCRIPT_LOCK.replace('{ name = "demo" }', requirement)
    elif location == "dependencies":
        content = _SCRIPT_LOCK + f"dependencies = [{requirement}]\n"
    else:
        content = _SCRIPT_LOCK + f"[package.optional-dependencies]\nhtml = [{requirement}]\n"
    lock.write_text(content)
    read("add", ".")
    if valid:
        check(stage)
    else:
        with pytest.raises(guard.Refused):
            check(stage)


@pytest.mark.parametrize("specifier", ["==0.30.1", ">=1.0, !=1.1.*, <2"])
def test_script_lock_manifest_specifier(script_repo, specifier):
    read, _, lock, check = script_repo
    lock.write_text(_SCRIPT_LOCK.replace('{ name = "demo" }',
                                         f'{{ name = "demo", specifier = "{specifier}" }}'))
    read("add", ".")
    check(True)
    check(False)


@pytest.mark.parametrize("old,new", [
    ('[[package]]\nname = "demo"', '[[package]]\nname = "!"'),
    ('[[package]]', '[[package]]\noptional-dependencies = { "!" = [] }'),
    ('{ name = "demo" }', '{ name = "demo", specifier = "==1.0,>>>" }'),
    (">=3.12", ">>>"),
    (">=3.12", ">=3.12,"),
    (">=3.12", "~=3"),
    (">=3.12", ">=3.*"),
    ('version = "1.0"', 'version = "1..0"'),
    ("pypi.org", "private.invalid"),
    ('registry = "https://pypi.org/simple"', 'git = "https://code.invalid/demo"'),
    ('registry = "https://pypi.org/simple"', 'path = "."'),
    ("files.pythonhosted.org", "user:pass@files.pythonhosted.org"),
    ("files.pythonhosted.org", "files.pythonhosted.org@other.invalid"),
    ("files.pythonhosted.org", "files.pythonhosted.org.invalid"),
] + [
    ("demo-1.0-py3-none-any.whl", bad) for bad in (
        "", "aa/bb/", "demo.whl", "demo-1.0.tar.gz", "other-1.0-py3-none-any.whl",
        "demo-2.0-py3-none-any.whl", "demo-1.0-py3--any.whl",
        "demo-1.0-py3-none.whl", "demo-1.0-py3-none-any..win32.whl",
        "/demo-1.0-py3-none-any.whl", "../demo-1.0-py3-none-any.whl",
        "a/./demo-1.0-py3-none-any.whl", "demo-1.0-py3-none-any.whl/",
    )
] + [
    ("demo-1.0.tar.gz", "demo-1.0-py3-none-any.whl"),
    ("demo-1.0.tar.gz", "demo.tar.gz"),
    ("demo-1.0.tar.gz", "other-1.0.tar.gz"),
    ("demo-1.0.tar.gz", "demo-1.1.tar.gz"),
    ("version = 1", "version = true"),
    ("revision = 3", "revision = true"),
    ("revision = 3", "revision = 0"),
    ("revision = 3", "revision = 4"),
    ("revision = 3", "revision = 4294967296"),
    ("size = 1", "size = true"),
    ("size = 1", "size = -1"),
    ("size = 2", "size = 1.5"),
    ("size = 2", "size = 9223372036854775808"),
    ("size = 1", "size = 18446744073709551616"),
    ("size = 1", 'size = 1, upload-time = "!"'),
    ('"2024-01-01T00:00:00Z"', "true"),
    ("2024-01-01T00:00:00Z", "!"),
    ("2024-01-01T00:00:00Z", "2023-02-29T00:00:00Z"),
    ("2024-01-01T00:00:00Z", "2024-01-01T24:00:00Z"),
    ("2024-01-01T00:00:00Z", "2024-01-01T00:00:00"),
    ("2024-01-01T00:00:00Z", "2024-01-01T00:00:00.1234Z"),
    ("demo-1.0-py3-none-any.whl", "demo-1.0-py3-none-any.whl?query"),
    ("demo-1.0-py3-none-any.whl", "demo-1.0-py3-none-any.whl#fragment"),
    ("demo-1.0-py3-none-any.whl", LOCK_SUM + ".whl"),
    ("size = 1", "extra = 1, size = 1"),
    ("revision = 3", "revision = 3 # node.example.test"),
    ("revision = 3", "revision = 3 # comment"),
    ("revision = 3", "revision = 3\nunknown = 1"),
    ("[[package]]", "[[package]"),
    ("sha256:", "sha512:"),
    (LOCK_SUM, LOCK_SUM[:-1]),
    ('name = "demo"', f'name = "{LOCK_SUM}"'),
])
@pytest.mark.parametrize("stage", [True, False])
def test_script_lock_refuses_unproved_content(script_repo, old, new, stage):
    read, _, lock, check = script_repo
    lock.write_text(_SCRIPT_LOCK.replace(old, new, 1))
    read("add", ".")
    with pytest.raises(guard.Refused):
        check(stage)


@pytest.mark.parametrize("case", ["intent", "deleted", "empty", "nonempty"])
def test_script_lock_staged_script_membership(script_repo, case):
    read, script, lock, check = script_repo
    if case == "intent":
        read("add", "-N", str(script))
    elif case == "deleted":
        read("add", str(script))
        read("commit", "-qm", "script")
        read("rm", "--cached", str(script))
    else:
        if case == "nonempty":
            script.write_text("pass\n")
        read("add", str(script))
        script.unlink()  # The index still contains the script.
    read("add", str(lock))
    if case in ("intent", "deleted"):
        with pytest.raises(guard.Refused):
            check(True)
        with pytest.raises(guard.Refused):
            check(False)
    else:
        check(True)
        check(False)


@pytest.mark.parametrize("case", ["missing", "untracked", "other", "partial", "symlink"])
def test_script_lock_requires_complete_tracked_pair(script_repo, case):
    read, script, lock, check = script_repo
    if case in ("missing", "symlink"):
        script.unlink()
    if case == "symlink":
        script.symlink_to(lock.name)
    if case == "other":
        lock.rename(lock.with_suffix(".other.lock"))
    read("add", str(lock) if case == "untracked" else ".")
    if case == "partial":
        lock.write_text(_SCRIPT_LOCK.replace("size = 1", "size = 7"))
    with pytest.raises(guard.Refused):
        check(True)


@pytest.mark.parametrize("word,kind", [
    ("node.example.test", "configured-internal-host"),
    ("example-private123", "configured-item-id"),
])
def test_script_lock_scans_unchanged_artifact(script_repo, word, kind):
    read, _, lock, check = script_repo
    lock.write_text(_SCRIPT_LOCK.replace("demo-1.0-py3-none-any.whl", word + "/demo-1.0-py3-none-any.whl"))
    read("add", ".")
    read("commit", "-qm", "existing")
    lock.write_text(lock.read_text().replace("size = 1", "size = 7"))
    read("add", ".")
    with pytest.raises(guard.Refused, match=kind):
        check(True)


@pytest.mark.parametrize("stage", [True, False])
@pytest.mark.parametrize("present", [False, True])
def test_script_lock_checks_tracker_on_unchanged_artifact(script_repo, monkeypatch, stage, present):
    read, _, lock, check = script_repo
    seen = []

    def exists(candidate):
        seen.append(candidate)
        return present and candidate == "r1ab"

    monkeypatch.setattr(guard, "item_checker", lambda: exists)
    lock.write_text(_SCRIPT_LOCK.replace("demo-1.0-py3-none-any.whl", "r1ab/demo-1.0-py3-none-any.whl"))
    read("add", ".")
    read("commit", "-qm", "existing")
    lock.write_text(lock.read_text().replace("size = 1", "size = 7"))
    read("add", ".")

    if present:
        with pytest.raises(guard.Refused, match="script lock: item-id"):
            check(stage)
    else:
        check(stage)
    assert "r1ab" in seen


@pytest.mark.parametrize("content", ["", "broken", "binary\0data"])
def test_script_lock_no_valid_post_image(script_repo, content):
    read, _, lock, check = script_repo
    lock.write_text(content)
    read("add", ".")
    with pytest.raises(guard.Refused):
        check(True)


def test_script_lock_configured_digest_still_refuses(script_repo, publication_policy):
    read, _, _, check = script_repo
    with (publication_policy / "shantytown.toml").open("a") as config:
        config.write("digest = '[a-f0-9]{64}'\n")
    read("add", ".")
    with pytest.raises(guard.Refused, match="configured-digest"):
        check(False)


def test_script_lock_patch_must_match_post_image(script_repo):
    read, _, _, _ = script_repo
    read("add", ".")

    def mismatch(*args):
        value = read(*args)
        return value.replace("size = 1", "size = 9") if args[0] == "diff" else value

    with pytest.raises(guard.Refused, match="patch mismatch"):
        guard.staged(mismatch, "lock", public=True)


_TARGET = "example/project"
_PINS = "fixtures/artifacts.toml"
_SOURCE = "sample/installer.rs"
_SUM = hashlib.sha256(b"archive").hexdigest()
_OTHER = hashlib.sha256(b"wheel").hexdigest()
_TABLE = f'[checksums]\nlinux = "{_SUM}"\nmac = "{_OTHER}"\n'
_CODE = f'''const WHEEL_SHA256: &str =
    "{_OTHER}";

fn install() {{
    let wheel = download();
    verify(wheel, WHEEL_SHA256);
}}
'''


def _proof(path, text, checksums):
    import json
    return f"""
[[publication.release_pins]]
forge = "github"
repo = "{_TARGET}"
path = "{path}"
file_sha256 = "{hashlib.sha256(text.encode()).hexdigest()}"
checksums = {json.dumps(checksums)}
"""


@pytest.fixture
def pins_repo(script_repo, tmp_path, tmp_path_factory, publication_policy, monkeypatch):
    read, *_ = script_repo
    root = tmp_path_factory.mktemp("policy")
    config = root / "shantytown.toml"
    config.write_text((publication_policy / config.name).read_text()
                      + _proof(_PINS, _TABLE, [_SUM, _OTHER])
                      + _proof(_SOURCE, _CODE, [_OTHER]))
    monkeypatch.setenv("SHANTY_ROOT", str(root))
    monkeypatch.setattr("shantytown.cli._default_root", lambda: root)

    def stage(path, text):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        read("add", path)
        return file

    return read, stage, config


def _check_both(read, error=None, repo=_TARGET, forge="github"):
    from contextlib import nullcontext

    def check():
        return pytest.raises(guard.Refused, match=error) if error else nullcontext()

    base = read("rev-parse", "HEAD")
    with check():
        guard.staged(read, "pin", public=True, repo=repo, forge=forge)
    read("commit", "-qm", "pin")
    with check():
        guard.commits(read, base, read("rev-parse", "HEAD"), repo=repo, forge=forge)


@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
def test_reviewed_release_uses_index_and_each_commit(pins_repo, path, text):
    read, stage, _ = pins_repo
    bad = text.replace(_OTHER, "ab" * 32)
    stage(path, text.replace(_OTHER, "old"))
    read("commit", "-qm", "baseline")
    stage(path, text).write_text(bad)
    _check_both(read)
    base = read("rev-parse", "HEAD")
    stage(path, bad).write_text(text)
    _check_both(read, "digest")
    stage(path, text)
    read("commit", "-qm", "restore")
    with pytest.raises(guard.Refused, match="digest"):
        guard.commits(read, base, read("rev-parse", "HEAD"), repo=_TARGET)


@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
@pytest.mark.parametrize("repo,forge,prefix", [
    (None, "github", ""),
    ("other/project", "github", ""),
    (_TARGET, "forgejo", ""),
    (_TARGET, None, ""),
    (_TARGET, "github", "other/"),
])
def test_reviewed_release_scope(pins_repo, path, text, repo, forge, prefix):
    read, stage, _ = pins_repo
    stage(prefix + path, text)
    _check_both(read, "digest", repo, forge)


@pytest.mark.parametrize("text", [
    f'version = "1"\nsha256 = "{_SUM}"\n',
    'assert_eq!(\n    format!("{:x}", Sha256::digest(bytes)),\n    "' + _SUM + '"\n);\n',
])
@pytest.mark.parametrize("repo", ["other/project", _TARGET])
def test_generic_proofs_only_excluded_for_bound_target(pins_repo, text, repo):
    read, stage, _ = pins_repo
    stage(_PINS, text)
    _check_both(read, "digest" if repo == _TARGET else None, repo)


@pytest.mark.parametrize("path,text", [
    (_SOURCE, _CODE.replace("    let wheel", '    let decoy = r##"\n    let wheel')
     .replace("\n}", '\n"##;\n}')),
    (_SOURCE, _CODE.replace("verify(", "skip(")),
    (_SOURCE, _CODE.replace("download()", "different()")),
    (_SOURCE, _CODE.replace("const WHEEL", "// const WHEEL")),
    (_PINS, _TABLE.replace("linux", "other")),
    (_PINS, _TABLE.replace("[checksums]", "[other]")),
    (_PINS, _TABLE + f'# {_OTHER}\n'),
    (_PINS, _TABLE.replace(_SUM, _OTHER)),
    (_PINS, _TABLE.replace(_SUM, "short")),
    (_PINS, _TABLE + 'other_sha256 = "' + "aa" * 32 + '"\n'),
])
def test_unreviewed_post_image_refused(pins_repo, path, text):
    read, stage, _ = pins_repo
    stage(path, text)
    _check_both(read, "digest provenance")


@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
@pytest.mark.parametrize("failure", ["missing", "shift", "size", "configured", "configured-binary", "unlisted"])
def test_proof_fails_closed(pins_repo, path, text, failure):
    read, stage, config = pins_repo
    stage(path, text)
    if failure == "configured-binary":
        stage(".gitattributes", f"{path} binary\n")
    if failure.startswith("configured"):
        config.write_text(config.read_text().replace(
            "[publication.denylist]", "[publication.denylist]\ndigest = '[a-f0-9]{64}'"))
    if failure == "unlisted":
        config.write_text(config.read_text().replace(_OTHER, "ac" * 32))

    def inconsistent(*args):
        if args[0] == "show":
            if failure == "missing":
                raise OSError
            if failure == "shift":
                return "\n" + read(*args)
        if args[0] == "ls-tree" and failure == "size":
            return read(*args).replace(f"{len(text)}\t", "0\t")
        return read(*args)

    _check_both(inconsistent, "configured-digest" if failure.startswith("configured") else "digest")


@pytest.mark.parametrize("explicit", [True, False])
def test_candidate_cannot_supply_policy(pins_repo, publication_policy, monkeypatch, explicit):
    read, stage, config = pins_repo
    (publication_policy / config.name).write_text(config.read_text())
    monkeypatch.setattr("shantytown.cli._default_root", lambda: publication_policy)
    if explicit:
        monkeypatch.setenv("SHANTY_ROOT", str(publication_policy))
    else:
        monkeypatch.delenv("SHANTY_ROOT")
    stage(_SOURCE, _CODE)
    _check_both(read, "origin unproved" if explicit else "digest")


@pytest.mark.parametrize("extra,kind", [
    ("# " + _SUM, "digest"),
    ('token = "' + "z" * 30 + '"', "token"),
    ("# node.example.test", "configured-internal-host"),
    ("# " + _OTHER, "ambiguous"),
])
def test_reviewed_file_other_hits_refuse(pins_repo, extra, kind):
    read, stage, config = pins_repo
    text = _CODE + extra + "\n"
    config.write_text(config.read_text().replace(
        _proof(_SOURCE, _CODE, [_OTHER]), _proof(_SOURCE, text, [_OTHER])))
    stage(_SOURCE, text)
    _check_both(read, kind)


@pytest.mark.parametrize("repo,allowed", [(_TARGET, True), ("other/project", False)])
def test_release_pin_commit_hook_uses_job_binding(pins_repo, tmp_path, repo, allowed):
    from shantytown import job_commit

    read, *_ = pins_repo
    job = tmp_path / "job"
    read("worktree", "add", "-b", "pins", str(job))
    assert job_commit.install(job, public=True, repo=repo) == "installed"
    pins = job / _PINS
    pins.parent.mkdir()
    pins.write_text(_TABLE)
    read("-C", str(job), "add", _PINS)
    result = git("-C", job, "commit", "-m", "pin")
    if allowed:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode and "digest" in result.stderr


def test_release_proof_requires_regular_file(pins_repo, tmp_path):
    read, stage, _ = pins_repo
    source = stage(_SOURCE, _CODE)
    source.unlink()
    source.symlink_to(_CODE)
    read("add", _SOURCE)
    _check_both(read, "digest provenance")


@pytest.mark.parametrize("change", ["path", "digest", "duplicate", "forge", "empty", "extra"])
def test_release_proof_configuration_refuses_invalid_entries(pins_repo, change):
    _, _, config = pins_repo
    original = _proof(_SOURCE, _CODE, [_OTHER])
    invalid = {
        "path": original.replace(_SOURCE, "../file"),
        "digest": original.replace(_OTHER, "short"),
        "duplicate": original + original,
        "forge": original.replace("github", "unknown"),
        "empty": _proof(_SOURCE, _CODE, []),
        "extra": original + "unverified = true\n",
    }
    config.write_text(config.read_text().replace(original, invalid[change]))
    with pytest.raises(guard.Refused, match="configuration unreadable"):
        guard.policy()


@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
def test_default_push_reader_preserves_reviewed_file(pins_repo, tmp_path, monkeypatch, path, text):
    from shantytown import workspace

    read, stage, _ = pins_repo
    base = read("rev-parse", "HEAD")
    read("remote", "add", "origin", f"https://github.com/{_TARGET}.git")
    monkeypatch.setattr(p, "github", lambda url: {"visibility": "public"}
                        if url == f"repos/{_TARGET}" else {"sha": base})
    run = workspace.run_with_group_timeout

    def local_fetch(command, *args, **kwargs):
        if command[3] == "fetch":
            command = [*command[:-2], str(tmp_path), base]
        return run(command, *args, **kwargs)

    monkeypatch.setattr(workspace, "run_with_group_timeout", local_fetch)
    pushes = []

    def push(*args):
        pushes.append(args)
        return 0, "", ""

    stage(path, text)
    read("commit", "-qm", "pin")
    result, = workspace.push_every_remote(tmp_path, "HEAD", "topic", push_run=push)
    assert result.ok, result.reason
    base = read("rev-parse", "HEAD")
    stage(path, text.rstrip())
    read("commit", "-qm", "remove final newline")
    result, = workspace.push_every_remote(tmp_path, "HEAD", "topic", push_run=push)
    assert not result.ok and "digest provenance" in result.reason
    assert len(pushes) == 1


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
def test_binary_change_to_reviewed_file_refused(pins_repo, staged, path, text):
    read, stage, _ = pins_repo
    stage(".gitattributes", f"{path} binary\n")
    stage(path, text)
    read("commit", "-qm", "reviewed baseline")
    base = read("rev-parse", "HEAD")
    stage(path, text + "changed\n")
    assert "Binary files" in read("diff", "--cached")
    if not staged:
        read("commit", "-qm", "change binary")
    with pytest.raises(guard.Refused, match="digest provenance"):
        if staged:
            guard.staged(read, "pin", public=True, repo=_TARGET)
        else:
            guard.commits(read, base, read("rev-parse", "HEAD"), repo=_TARGET)


@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
@pytest.mark.parametrize("binary", [False, True])
def test_merge_only_release_change(pins_repo, path, text, binary):
    read, stage, _ = pins_repo
    if binary:
        stage(".gitattributes", f"{path} binary\n")
    stage(path, text)
    read("commit", "-qm", "baseline")
    base = read("rev-parse", "HEAD")
    tree = read("write-tree").strip()
    other = read("commit-tree", tree, "-p", base, "-m", "other").strip()
    read("commit", "--allow-empty", "-qm", "topic")
    read("merge", "--no-commit", other)
    stage(path, text + "changed\n")
    _check_both(read, "digest provenance")
    stage(path, text)
    read("commit", "-qm", "restore")
    with pytest.raises(guard.Refused, match="digest provenance"):
        guard.commits(read, base, read("rev-parse", "HEAD"), repo=_TARGET)


@pytest.mark.parametrize("allowed", [False, True])
def test_binary_merge_differs_only_from_second_parent(pins_repo, allowed):
    read, stage, _ = pins_repo
    stage(".gitattributes", f"{_SOURCE} binary\n")
    stage(_SOURCE, _CODE if allowed else _CODE + "changed\n")
    read("commit", "-qm", "baseline")
    stage(_SOURCE, "other\n")
    other = read("commit-tree", read("write-tree").strip(), "-p", "HEAD", "-m", "other").strip()
    read("restore", "--staged", "--worktree", "--", _SOURCE)
    read("merge", "--no-commit", "--no-ff", "-s", "ours", other)
    if not allowed:
        _check_both(read, "digest provenance")
        return
    base = read("rev-parse", "HEAD")
    guard.staged(read, "merge", public=True, repo=_TARGET)
    read("commit", "-qm", "merge")
    head = read("rev-parse", "HEAD")
    with pytest.raises(guard.Refused, match="digest provenance"):
        guard.commits(read, base, head, repo=_TARGET)
    guard.commits(read, base, head, repo=_TARGET, public_base=lambda: other)


@pytest.mark.parametrize("path,text", [(_PINS, _TABLE), (_SOURCE, _CODE)])
@pytest.mark.parametrize("binary", [False, True])
def test_restored_side_history(pins_repo, path, text, binary, tmp_path, monkeypatch):
    from shantytown import workspace

    read, stage, _ = pins_repo
    if binary:
        stage(".gitattributes", f"{path} binary\n")
    stage(path, text)
    read("commit", "-qm", "baseline")
    base = read("rev-parse", "HEAD")
    tree = read("write-tree")
    stage(path, text + "unreviewed\n")
    bad = read("commit-tree", read("write-tree"), "-p", base, "-m", "change")
    restored = read("commit-tree", tree, "-p", bad, "-m", "restore")
    read("restore", "--staged", "--worktree", "--", path)
    read("commit", "--allow-empty", "-qm", "topic")
    read("merge", "--no-edit", restored)
    head = read("rev-parse", "HEAD")
    guard.commits(read, restored, head, repo=_TARGET)
    guard.commits(read, base, head, repo="other/project")
    with pytest.raises(guard.Refused, match="digest provenance"):
        guard.commits(read, base, head, repo=_TARGET)

    # A tracking ref alone must not exempt a side branch from the push check.
    read("update-ref", "refs/remotes/origin/main", restored)
    read("remote", "add", "origin", f"https://github.com/{_TARGET}.git")
    main = base

    def github(url):
        return {
            f"repos/{_TARGET}": {"visibility": "public", "default_branch": "main"},
            f"repos/{_TARGET}/commits/topic": {"sha": base},
            f"repos/{_TARGET}/git/ref/heads/main": {"object": {"sha": main}},
        }[url]

    run = workspace.run_with_group_timeout

    def local_fetch(command, *args, **kwargs):
        if command[3] == "fetch":
            command = [*command[:-2], str(tmp_path), command[-1]]
        return run(command, *args, **kwargs)

    monkeypatch.setattr(p, "github", github)
    monkeypatch.setattr(workspace, "run_with_group_timeout", local_fetch)
    pushes = []

    def push(*args):
        pushes.append(args)
        return 0, "", ""

    result, = workspace.push_every_remote(tmp_path, "HEAD", "topic", push_run=push)
    assert not result.ok and "digest provenance" in result.reason
    assert not pushes
    main = restored
    result, = workspace.push_every_remote(tmp_path, "HEAD", "topic", push_run=push)
    assert result.ok, result.reason
    assert len(pushes) == 1
