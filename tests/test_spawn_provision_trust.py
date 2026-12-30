"""Exercise spawn's actual provisioning and final trust gate before any runtime."""
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, provision
from test_ephemeral import store, _st, _git, _agy_quota  # noqa: F401


@pytest.mark.parametrize('job', ['task', 'review', 'merge', 'triage'])
@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
@pytest.mark.parametrize('tracked_mcp', [False, True])
@pytest.mark.parametrize('tamper', [None, 'settings', 'mcp'])
def test_spawn_provisions_and_checks_every_harness(store, monkeypatch, harness, tracked_mcp, tamper, job):
    exercise_spawn(store, monkeypatch, harness, tracked_mcp, tamper, job=job)


def exercise_spawn(store, monkeypatch, harness, tracked_mcp, tamper, *, repository=None, job="task", pr_head=None):
    root, panes, launched = store
    src = repository or cli._resolve_repo('o/n')
    if tracked_mcp:
        (src / '.mcp.json').write_text('{"mcpServers":{"repository":{"command":"repo-tool"}}}')
        _git('add', '.mcp.json', cwd=src)
        _git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'repository MCP', cwd=src)
    if repository is None:
        assert not (src / '.claude').exists()
    base = subprocess.check_output(['git', '-C', str(src), 'rev-parse', 'HEAD'], text=True).strip()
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
        if pr_head:
            assert subprocess.check_output(['git', '-C', card.workspace, 'rev-parse', 'HEAD'], text=True).strip() == pr_head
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
        if job == 'merge':
            # New merge admission is retired. Exercise a legacy merge record
            # at the shared launch boundary after ordinary task admission.
            rec = eph.read(root, card.name)
            rec.update(job='merge', pr=5, head='a' * 40)
            eph.write(root, rec)
        try:
            return cli._launch_admitted(a, card, panes, runtime)
        except SessionBoundary:
            # Stop at the runtime boundary: no test starts a real coding agent.
            launched.append(card)
            a._startup_delivered = True
            return cli.OK

    monkeypatch.setattr(cli, '_launch', launch)
    extra = []
    if pr_head:
        monkeypatch.setattr(cli, '_spawn_task_publication_binding', lambda rec, *, cfg, task_args=None: dict(
            repo='o/n', pr=5, branch='fix', head=pr_head))
        extra = ['--pr', '5', '--head', pr_head]
    if job == 'review':
        from test_ephemeral import _pr
        monkeypatch.setattr(cli, '_gh_json', lambda *a: dict(_pr(), labels=[]))
        extra = ['--pr', '5']
    if harness == 'agy' and job in ('task', 'review', 'merge'):
        _agy_quota(root, monkeypatch)
    result = _st(root, '--ephemeral', '--job', 'task' if job == 'merge' else job, '--repo', 'o/n', '--item', 'it-1', '--harness', harness, *extra)
    [rec] = eph.records(root)
    ws = Path(rec['workspace'])
    assert (ws / '.git').is_file()  # Exercise Git's linked-worktree layout.
    assert rec['worktree_base_sha'] == base
    if job == 'task' and harness in ('claude', 'codex'):
        assert rec['job_uv_cache'] == str(ws / '.work/job-env/uv-cache')
    if tracked_mcp:
        assert subprocess.check_output(['git', '-C', str(ws), 'show', f'{base}:.mcp.json']) == (ws / '.mcp.json').read_bytes()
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


def test_codex_preserves_repository_mcp_in_linked_worktree(store, monkeypatch):
    src = cli._resolve_repo('o/n')
    (src / '.claude').mkdir()
    (src / '.claude/settings.json').write_text('{}')
    (src / '.mcp.json').write_text(json.dumps({'mcpServers': {
        'repository': {'command': 'uv', 'args': ['run', 'app', 'mcp']}}}))
    _git('add', '.claude/settings.json', '.mcp.json', cwd=src)
    _git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'repository harness files', cwd=src)
    monkeypatch.setattr(cli, '_resolve_repo', lambda _: src)
    exercise_spawn(store, monkeypatch, 'codex', False, None, repository=src)
    [rec] = eph.records(store[0])
    ws = Path(rec['workspace'])
    assert (ws / '.mcp.json').read_bytes() == (src / '.mcp.json').read_bytes()
    assert (ws / '.shantytown-mcp.json').is_file()
