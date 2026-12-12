"""Controller reads before a drained job has a credential environment."""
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
    assert cli._request_forge(req, cfg=cfg) == 'forgejo'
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
