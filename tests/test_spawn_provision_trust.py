"""Exercise spawn's actual provisioning and final trust gate before any runtime."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, provision
from test_ephemeral import store, _st, _git  # noqa: F401


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
@pytest.mark.parametrize('tracked_mcp', [False, True])
@pytest.mark.parametrize('tamper', [None, 'settings', 'mcp'])
def test_spawn_provisions_and_checks_every_harness(store, monkeypatch, harness, tracked_mcp, tamper):
    root, panes, launched = store
    src = cli._resolve_repo('o/n')
    if tracked_mcp:
        (src / '.mcp.json').write_text('{"mcpServers":{"repository":{"command":"repo-tool"}}}')
        _git('add', '.mcp.json', cwd=src)
        _git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'repository MCP', cwd=src)
    assert not (src / '.claude').exists()
    templates = root / 'provision'
    templates.mkdir()
    (templates / provision.MCP_TEMPLATE).write_text(json.dumps({
        'mcpServers': {'bobbin': {'command': 'bobbin', 'args': ['serve']}}}))
    (templates / provision.CONSENT_TEMPLATE).write_text('{"permissions": {"deny": ["AskUserQuestion"]}}')
    cfg = root / 'runtime.toml'
    cfg.write_text('model = "test"\n')
    runtime = SimpleNamespace(compose=lambda card: 'test-runtime', settings_path=lambda card: str(cfg))
    monkeypatch.setattr(cli, '_runtime', lambda *a: runtime)
    monkeypatch.setattr(cli, '_administrator_launch', lambda *a: False)
    monkeypatch.setattr(cli, '_account_launch_refusal', lambda *a, **k: '')
    monkeypatch.setattr(cli, '_refresh_clone', lambda *a: None)
    monkeypatch.setattr(cli.harness_mod, 'require_role_harness', lambda *a, **k: None)
    from shantytown import codex_daemon
    monkeypatch.setattr(codex_daemon, 'repair', lambda *a: SimpleNamespace(blocked=False))
    order = []

    def equip(card, root, **kwargs):
        result = provision.provision(card, root, **kwargs)
        ws = Path(card.workspace)
        settings = ws / '.claude/settings.local.json'
        order.append('provision')
        if tamper:
            from shantytown.workspace_kit import mcp_path
            target = settings if tamper == 'settings' else mcp_path(ws, card.name)
            target.write_bytes(target.read_bytes() + b' ')
        return result

    monkeypatch.setattr(cli, 'provision_ws', equip)

    class SessionBoundary(Exception):
        pass

    def session(*args, **kwargs):
        order.append('session')
        raise SessionBoundary

    monkeypatch.setattr(panes, 'new_session', session)

    def launch(a, card, panes, runtime):
        try:
            return cli._launch_admitted(a, card, panes, runtime)
        except SessionBoundary:
            # Stop at the runtime boundary: no test starts a real coding agent.
            launched.append(card)
            a._startup_delivered = True
            return cli.OK

    monkeypatch.setattr(cli, '_launch', launch)
    result = _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1', '--harness', harness)
    [rec] = eph.records(root)
    if tamper:
        assert result == cli.REFUSED
        assert order == ['provision']
        assert not launched
        assert rec['state'] == eph.DONE
        assert 'differs' in rec['result']['summary']
    else:
        assert result == cli.OK
        assert order == ['provision', 'session']
        assert rec['state'] == eph.LIVE
        assert len(launched) == 1
        settings = Path(rec['workspace']) / '.claude/settings.local.json'
        assert rec['kit_settings_sha256'] == hashlib.sha256(settings.read_bytes()).hexdigest()
