"""Queue launch inherits controller runtime paths, not a source job's scratch."""
import pytest

from shantytown import ephemeral as eph
from test_ephemeral import _rec


def _queued(root):
    directory = eph.queue_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'q-fixture.json').write_text('{}')


@pytest.mark.parametrize('harness', ['claude', 'codex'])
@pytest.mark.parametrize('bus', [None, 'unix:path=/run/user/1234/bus'])
@pytest.mark.parametrize('explicit_source', [False, True])
def test_finished_job_drains_with_captured_controller_runtime(tmp_path, monkeypatch, harness, bus, explicit_source):
    monkeypatch.setenv('XDG_RUNTIME_DIR', '/run/user/1234')
    if bus is None:
        monkeypatch.delenv('DBUS_SESSION_BUS_ADDRESS', raising=False)
    else:
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', bus)
    rec = _rec(tmp_path, harness=harness, workspace=str(tmp_path / 'source-job'))
    assert rec['controller_runtime_env'] == {
        'XDG_RUNTIME_DIR': '/run/user/1234', 'DBUS_SESSION_BUS_ADDRESS': bus}
    _queued(tmp_path)
    if explicit_source:
        monkeypatch.delenv('SHANTY_AGENT', raising=False)
    else:
        monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    scratch = eph.codex_job_tool_env(rec)['XDG_RUNTIME_DIR']
    monkeypatch.setenv('XDG_RUNTIME_DIR', scratch)
    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'unix:path=/job-local/bus')
    calls = []
    monkeypatch.setattr(eph.subprocess, 'Popen', lambda *a, **kw: calls.append(kw))
    assert eph.kick_drain(tmp_path, source=rec['name'] if explicit_source else None)
    env = calls[0]['env']
    assert env['XDG_RUNTIME_DIR'] == '/run/user/1234'
    assert env.get('DBUS_SESSION_BUS_ADDRESS') == bus
    assert 'SHANTY_AGENT' not in env
    assert eph.codex_job_tool_env(rec)['XDG_RUNTIME_DIR'] == scratch


def test_controller_drain_keeps_its_runtime_environment(tmp_path, monkeypatch):
    _queued(tmp_path)
    monkeypatch.delenv('SHANTY_AGENT', raising=False)
    monkeypatch.setenv('XDG_RUNTIME_DIR', '/run/user/1234')
    calls = []
    monkeypatch.setattr(eph.subprocess, 'Popen', lambda *a, **kw: calls.append(kw))
    assert eph.kick_drain(tmp_path)
    assert calls[0]['env']['XDG_RUNTIME_DIR'] == '/run/user/1234'


def test_legacy_job_scratch_cannot_become_controller_runtime(tmp_path, monkeypatch):
    rec = _rec(tmp_path, harness='codex', workspace=str(tmp_path / 'source-job'))
    rec.pop('controller_runtime_env', None)
    eph.write(tmp_path, rec)
    _queued(tmp_path)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setenv('XDG_RUNTIME_DIR', eph.codex_job_tool_env(rec)['XDG_RUNTIME_DIR'])
    calls = []
    monkeypatch.setattr(eph.subprocess, 'Popen', lambda *a, **kw: calls.append(kw))
    assert eph.kick_drain(tmp_path) is False
    assert calls == []
    assert list(eph.queue_dir(tmp_path).glob('q-*.json'))


def test_teardown_names_the_ended_job_even_without_agent_environment(tmp_path, monkeypatch):
    from shantytown import tmux
    from types import SimpleNamespace
    monkeypatch.delenv('SHANTY_AGENT', raising=False)
    monkeypatch.setattr(tmux, 'Tmux', lambda **kw: SimpleNamespace(
        kill_session=lambda n: None, job_alive=lambda n: False))
    monkeypatch.setattr(eph, 'teardown', lambda *a, **kw: None)
    calls = []
    monkeypatch.setattr(eph, 'kick_drain', lambda root, **kw: calls.append(kw))
    assert eph.main(['teardown', '--root', str(tmp_path), 'eph-task-abcdef']) == 0
    assert calls == [{'source': 'eph-task-abcdef'}]


def test_pre_move_job_scratch_is_still_recognised_as_legacy(tmp_path, monkeypatch):
    rec = _rec(tmp_path, harness='codex', workspace=str(tmp_path / 'source-job'))
    rec.pop('controller_runtime_env', None)
    eph.write(tmp_path, rec)
    _queued(tmp_path)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    old = (tmp_path / 'source-job').absolute() / '.work' / 'job-env' / 'run'
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(old))
    calls = []
    monkeypatch.setattr(eph.subprocess, 'Popen', lambda *a, **kw: calls.append(kw))
    assert eph.kick_drain(tmp_path) is False
    assert calls == []
