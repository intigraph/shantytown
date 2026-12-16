"""A job's assigned seed survives its startup anchor without an owner scan."""
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, plate_publish
from shantytown.protocols import WorkItem, CouldNotLook
from shantytown.tmux import NullPanes


def setup_job(tmp_path, monkeypatch, *, state='live', item='fixture-seed'):
    name = 'eph-task-abc123'
    (tmp_path / 'crew').mkdir()
    (tmp_path / 'crew' / f'{name}.json').write_text(json.dumps({'role': 'worker'}))
    (tmp_path / 'ephemeral').mkdir()
    (tmp_path / 'ephemeral' / f'{name}.json').write_text(json.dumps(
        {'name': name, 'item': item, 'state': state}))
    monkeypatch.setattr(cli, 'Tmux', lambda *a, **k: NullPanes())
    monkeypatch.setattr(cli, '_plate', lambda *a, **k: lambda who: None)
    plate_publish.publish_id(tmp_path, name, 'fixture-seed', source='spawn')
    return name


@pytest.mark.parametrize('revision,tx', [(17, 42), (None, None)])
def test_spawn_then_anchor_retains_live_job_seed(tmp_path, monkeypatch, capsys, revision, tx):
    name = setup_job(tmp_path, monkeypatch)
    calls = []
    def get(seed):
        calls.append(seed)
        return WorkItem(seed, title='job seed', assignee='permanent-owner', revision=revision, tx=tx)
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(get=get))
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == 0
    assert json.loads(capsys.readouterr().out)['item']['id'] == 'fixture-seed'
    assert plate_publish.read(tmp_path, name) == 'fixture-seed'
    assert calls == ['fixture-seed']
    data = json.loads(plate_publish.plate_path(tmp_path, name).read_text())
    assert (data['source'], data['revision'], data['tx']) == ('anchor', revision, tx)


@pytest.mark.parametrize('state,status', [('done', 'open'), ('ending', 'open'),
                                          ('live', 'closed')])
def test_ended_job_or_closed_seed_clears_plate(tmp_path, monkeypatch, state, status):
    name = setup_job(tmp_path, monkeypatch, state=state)
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(
        get=lambda seed: WorkItem(seed, status=status)))
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == 0
    assert plate_publish.read(tmp_path, name) is None


def test_unreadable_job_seed_does_not_publish_empty(tmp_path, monkeypatch, capsys):
    name = setup_job(tmp_path, monkeypatch)
    def get(seed):
        raise CouldNotLook('fixture unavailable')
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(get=get))
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == cli.CANNOT_TELL
    assert 'UNKNOWN' in capsys.readouterr().err
    assert plate_publish.read(tmp_path, name) == 'fixture-seed'


@pytest.mark.parametrize('change', [{'name': 'eph-task-ffffff'}, {'item': None},
                                    {'deadline': True}, {'deadline': float('nan')},
                                    {'state': 'unknown'}])
def test_invalid_binding_is_unknown(tmp_path, monkeypatch, change, capsys):
    name = setup_job(tmp_path, monkeypatch)
    path = tmp_path / 'ephemeral' / f'{name}.json'
    record = json.loads(path.read_text())
    path.write_text(json.dumps(dict(record, **change)))
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(
        get=lambda seed: pytest.fail('invalid binding must not read a seed')))
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == cli.CANNOT_TELL
    assert 'UNKNOWN' in capsys.readouterr().err
    assert plate_publish.read(tmp_path, name) == 'fixture-seed'


@pytest.mark.parametrize('case', ['expired', 'missing-seed'])
def test_absent_binding_or_seed_clears(tmp_path, monkeypatch, case):
    name = setup_job(tmp_path, monkeypatch)
    path = tmp_path / 'ephemeral' / f'{name}.json'
    if case == 'expired':
        record = json.loads(path.read_text())
        path.write_text(json.dumps(dict(record, deadline=1)))
    def get(seed):
        assert case == 'missing-seed'
        raise LookupError(seed)
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(get=get))
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == 0
    assert plate_publish.read(tmp_path, name) is None


def test_root_without_controller_ledger_preserves_spawn_observation(tmp_path, monkeypatch, capsys):
    name = setup_job(tmp_path, monkeypatch)
    (tmp_path / 'ephemeral' / f'{name}.json').unlink()
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(
        get=lambda seed: pytest.fail('missing ledger cannot authorize a read')))
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == cli.CANNOT_TELL
    assert 'UNKNOWN' in capsys.readouterr().err
    assert plate_publish.read(tmp_path, name) == 'fixture-seed'


def test_anchor_plate_write_failure_keeps_output(tmp_path, monkeypatch, capsys):
    name = setup_job(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, '_tracker', lambda *a, **k: SimpleNamespace(
        get=lambda seed: WorkItem(seed, revision=17, tx=42)))
    monkeypatch.setattr(plate_publish, 'publish_id', lambda *a, **k: False)
    assert cli.main(['--root', str(tmp_path), '--backend', 'files',
                     'anchor', name, '--json']) == 0
    assert json.loads(capsys.readouterr().out)['item']['id'] == 'fixture-seed'
