"""Controller reads before a drained job has a credential environment."""
from forge_fixtures import FORGEJO
import os
from pathlib import Path

import pytest

from shantytown import cli, config, ephemeral, forgejo_auth, pr_preflight


def deployment(root, targets='jobs'):
    (root / 'shantytown.toml').write_text(f"""
[env]
SHANTY_FORGE_URL = "https://forge.example"
[[credentials]]
name = "SHANTY_FORGE_TOKEN_FILE"
source = "file:{root / 'source'}"
deliver = "file"
to = ["{targets}"]
[[credentials]]
name = "UNRELATED"
source = "file:{root / 'missing'}"
deliver = "file"
to = ["jobs"]
""")
    return config.load(root)


def test_drained_binding(tmp_path, monkeypatch):
    cfg = deployment(tmp_path)
    (tmp_path / 'source').write_text('synthetic\n')
    paths = []
    repo = {'full_name': 'owner/repo'}
    rec = dict(forge='forgejo', repo='owner/repo', pr=7, resumed_from='prior')

    def read(api, path):
        assert api.host == 'forge.example'
        assert 'SHANTY_FORGE_TOKEN' not in api.environ
        assert forgejo_auth.token(api.environ) == 'synthetic'
        paths.append(Path(api.environ['SHANTY_FORGE_TOKEN_FILE']))
        assert 'SHANTY_FORGE_TOKEN_FILE' not in os.environ
        if path == 'repos/owner/repo':
            return dict(id=1, **repo)
        assert path == 'repos/owner/repo/pulls/7'
        return dict(number=7, state='open', head=dict(sha='a' * 40, repo=repo, ref='topic'),
                    base=dict(repo=repo, ref='main'))

    monkeypatch.setattr(pr_preflight.ForgejoAPI, '__call__', read)
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    req = ephemeral.Request('task', 'item-1', repo='owner/repo')
    assert cli._request_forge(req, cfg=cfg) == FORGEJO
    cli._spawn_drop_landed_resume(rec, cfg=cfg)
    assert cli._spawn_task_publication_binding(rec, cfg=cfg)['branch'] == 'topic'
    assert len(paths) == 3 and all(not p.exists() for p in paths)


def test_missing_source_refuses_even_with_ambient_token(tmp_path, monkeypatch):
    monkeypatch.setenv('SHANTY_FORGE_TOKEN', 'ambient')
    with pytest.raises(ephemeral.Refused, match='binding refused') as exc:
        cli._spawn_task_publication_binding(dict(forge='forgejo', repo='o/r', pr=1),
                                            cfg=deployment(tmp_path))
    assert 'ambient' not in str(exc.value)
    assert str(tmp_path) not in str(exc.value)


def test_crew_only_declaration_keeps_legacy_api(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: 'legacy')
    assert cli._spawn_api({'forge': 'forgejo'}, deployment(tmp_path, 'crew')) == 'legacy'
    assert cli._spawn_api({'forge': 'github'}, deployment(tmp_path)) == 'legacy'


def test_failed_request_cleans_up_and_ignores_ambient_url(tmp_path, monkeypatch):
    cfg = deployment(tmp_path)
    (tmp_path / 'source').write_text('synthetic')
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://other.example')
    paths = []

    def fail(api, path):
        assert api.host == 'forge.example'
        paths.append(Path(api.environ['SHANTY_FORGE_TOKEN_FILE']))
        raise OSError('unavailable')

    monkeypatch.setattr(pr_preflight.ForgejoAPI, '__call__', fail)
    with pytest.raises(ephemeral.Refused, match='transport'):
        cli._spawn_task_publication_binding(dict(forge='forgejo', repo='o/r', pr=1), cfg=cfg)
    assert len(paths) == 1 and not paths[0].exists()


from test_ephemeral import store  # noqa: E402, F401


def test_drain_authenticates_before_refusing_moved_head(store, monkeypatch, capsys):
    import subprocess
    import time
    from test_ephemeral import _st

    root, _, launched = store
    source = cli._resolve_repo('o/n')
    subprocess.run(['git', '-C', str(source), 'remote', 'set-url', 'origin',
                    'https://forge.example/o/n.git'], check=True)
    (root / 'source').write_text('synthetic')
    with (root / 'shantytown.toml').open('a') as out:
        out.write(f"""
[env]
SHANTY_FORGE_URL = "https://forge.example"
[[credentials]]
name = "SHANTY_FORGE_TOKEN_FILE"
source = "file:{root / 'source'}"
deliver = "file"
to = ["crew", "jobs"]
""")
    monkeypatch.setattr(cli, '_spawn_item_state', lambda a, item: 'open')
    req = ephemeral.Request('review', 'it-1', repo='o/n', forge='forgejo', pr=7, head='a' * 40)
    ephemeral.enqueue(root, ephemeral.ticket_for(req, harness='claude', priority=0,
                                                requester='boss', now=time.time()))

    def read(api, path):
        assert forgejo_auth.token(api.environ) == 'synthetic'
        repo = {'full_name': 'o/n'}
        return dict(number=7, state='open', head=dict(sha='b' * 40, repo=repo, ref='topic'),
                    base=dict(repo=repo, ref='main'))

    monkeypatch.setattr(pr_preflight.ForgejoAPI, '__call__', read)
    assert _st(root, '--drain') == cli.REFUSED
    assert 'review head moved' in capsys.readouterr().err
    assert not launched


@pytest.fixture
def private_target(tmp_path, monkeypatch):
    import subprocess
    from shantytown import spawn_preflight

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init")
    git("remote", "add", "origin", "git@alias.example:owner/repo.git")
    monkeypatch.setenv("SHANTY_FORGE_TOKEN", "reader-secret")
    monkeypatch.setenv("WRITER", "writer-secret")
    req = ephemeral.Request("task", "sample", repo="owner/repo", forge="forgejo",
                            checkout=str(tmp_path))
    metadata = dict(id=7, full_name=req.repo, private=True, internal=False)
    calls = []

    def check(reader, writer, delivery="env", *, configured=True):
        import io
        import json
        import urllib.error
        import urllib.request
        from types import SimpleNamespace

        configuration = """
[env]
SHANTY_FORGE_URL = "https://forge.example"
SHANTY_FORGE_HOST_ALIASES = "alias.example"
[ephemeral]
forge_token_ref = "env:WRITER"
"""
        if not configured:
            configuration = configuration[configuration.index("[ephemeral]"):]
        if delivery != "legacy":
            configuration += f"""
[[credentials]]
name = "SHANTY_FORGE_TOKEN{'_FILE' if delivery == 'file' else ''}"
source = "env:DELIVERED"
deliver = "{delivery}"
to = ["jobs"]
[[credentials]]
name = "UNRELATED"
source = "env:MISSING_UNRELATED"
deliver = "env"
to = ["jobs"]
"""
        (tmp_path / "shantytown.toml").write_text(configuration)

        def request(req, timeout):
            assert req.full_url == "https://forge.example/api/v1/repos/owner/repo"
            calls.append(req.get_header("Authorization"))
            if isinstance(writer, int):
                raise urllib.error.HTTPError(req.full_url, writer, "writer-secret", {}, None)
            return io.BytesIO(json.dumps({**metadata, **writer}).encode())

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: SimpleNamespace(open=request))
        return spawn_preflight.publication_readiness(
            req, api=lambda path: {**metadata, **reader}, root=tmp_path)

    return check, calls, git


@pytest.mark.parametrize("delivery", ["env", "file", "legacy"])
@pytest.mark.parametrize("push", [True, False])
def test_private_writer_permission(private_target, monkeypatch, delivery, push):
    check, calls, _ = private_target
    monkeypatch.setenv("DELIVERED", "delivered-secret")
    result = check({"permissions": {"push": not push}}, {"permissions": {"push": push}}, delivery)
    assert result == (("", None) if push else ("target repository denies push permission", None))
    assert calls == ["token writer-secret" if delivery == "legacy" else "token delivered-secret"]
    assert os.environ["SHANTY_FORGE_TOKEN"] == "reader-secret"


@pytest.mark.parametrize("writer", [401, 403, 404, {}, {"permissions": {"push": "true"}},
                                    {"full_name": "other/repo", "permissions": {"push": True}},
                                    {"id": 8, "permissions": {"push": True}}])
def test_unverified_writer_is_unknown(private_target, writer, capsys):
    check, calls, _ = private_target
    reason, unknown = check({"permissions": {"push": True}}, writer, "legacy")
    assert not reason and "UNKNOWN" in unknown
    assert calls == ["token writer-secret"]
    assert "secret" not in unknown + str(capsys.readouterr())


def test_missing_delivery_never_uses_legacy_or_reader(private_target, monkeypatch):
    check, calls, _ = private_target
    monkeypatch.delenv("DELIVERED", raising=False)
    reason, unknown = check({"permissions": {"push": True}}, {}, "file")
    assert not reason and "UNKNOWN" in unknown and not calls


@pytest.mark.parametrize("url", ["git@other.example:owner/repo", "git@alias.example:other/repo",
                                 "git@github.com:owner/repo"])
def test_mismatched_push_refuses_before_writer_read(private_target, url):
    check, calls, git = private_target
    git("remote", "set-url", "--push", "origin", url)
    reason, unknown = check({}, {}, "legacy")
    assert "does not match" in reason and unknown is None and not calls


@pytest.mark.parametrize("field", ["mirror", "archived"])
def test_read_only_private_repository_refuses_before_writer_read(private_target, field):
    check, calls, _ = private_target
    reason, unknown = check({field: True}, {}, "legacy")
    assert "archived" in reason and unknown is None and not calls


def test_ambient_controller_cannot_select_writer_destination(private_target, monkeypatch):
    check, calls, _ = private_target
    monkeypatch.setenv("SHANTY_FORGE_URL", "https://other.example")
    monkeypatch.setenv("SHANTY_FORGE_HOST_ALIASES", "alias.example")
    monkeypatch.setenv("DELIVERED", "delivered-secret")
    reason, unknown = check({}, {"permissions": {"push": True}}, configured=False)
    assert not reason and "UNKNOWN" in unknown and not calls
