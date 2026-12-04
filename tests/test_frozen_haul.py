"""Frozen items must survive automatic lifecycle passes byte for byte."""
from datetime import timedelta
import json

import pytest

from test_deferrals import MechanicalHarness, _row, _iso
from test_haul import _run


@pytest.mark.parametrize('label', ['hold', 'ceremony', 'revision-pinned', 'hold:signing'])
def test_lapsed_frozen_deferral_never_writes(tmp_path, label):
    row = _row(labels=[label], defer_until=_iso(timedelta(days=-1)), revision=7)
    h = MechanicalHarness(tmp_path, row)
    before = json.dumps(h.row, sort_keys=True)
    h.alerter.sweep()
    assert h.releases == []
    assert json.dumps(h.row, sort_keys=True) == before
    assert any(f'held: {label}' in line for line in h.logs)


@pytest.mark.parametrize('status', ['open', 'in_progress'])
def test_haul_does_not_claim_or_resume_frozen(monkeypatch, capsys, status):
    claims = []
    row = dict(id='fixture-frozen', assignee='billy', labels=['revision-pinned'], status=status)
    rows = {'ready': [row]} if status == 'open' else {'in_progress': [row]}
    rc, block = _run(monkeypatch, capsys, claims=claims, **rows)
    assert rc == 0 and block is None
    assert claims == []


def test_unlabelled_lapsed_deferral_still_releases(tmp_path):
    h = MechanicalHarness(tmp_path, _row(defer_until=_iso(timedelta(days=-1))))
    h.alerter.sweep()
    assert len(h.releases) == 1


def test_labels_and_prefixes_come_from_config(tmp_path):
    from shantytown.config import load
    from shantytown.frozen import is_frozen
    (tmp_path / 'shantytown.toml').write_text(
        '[haul]\nfrozen_labels = ["custom"]\nfrozen_label_prefixes = ["signing:"]\n')
    cfg = load(tmp_path)
    assert is_frozen({'labels': ['custom']}, config=cfg)
    assert is_frozen({'labels': ['signing:pending']}, config=cfg)
    assert not is_frozen({'labels': ['hold']}, config=cfg)
    h = MechanicalHarness(tmp_path, _row(labels=['custom'], defer_until=_iso(timedelta(days=-1))))
    h.alerter.sweep()
    assert h.releases == []


def test_fresh_deferral_read_can_freeze_candidate(tmp_path):
    row = _row(defer_until=_iso(timedelta(days=-1)))
    h = MechanicalHarness(tmp_path, row, show=lambda _: dict(row, labels=['ceremony']))
    h.alerter.sweep()
    assert h.releases == []
    assert any('held: ceremony' in line for line in h.logs)


@pytest.mark.parametrize('label', ['hold', 'revision-pinned'])
@pytest.mark.parametrize('status', ['open', 'in_progress'])
def test_tend_skips_frozen_items_with_census(tmp_path, monkeypatch, label, status):
    from test_idle_fleet import _hauling_world
    claims = []
    row = dict(id='fixture-frozen', assignee='billy', status=status, labels=[label])
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=claims,
                                  in_progress=[row] if status == 'in_progress' else [])
    alerter._bd_ready = lambda: [row] if status == 'open' else []
    logs = []
    alerter._log = logs.append
    alerter.sweep([])
    assert claims == []
    assert not any('fixture-frozen' in text for _, text in panes.sent)
    assert any(f'held: {label}' in line for line in logs)
    assert any('held items: 1' in line for line in logs)


@pytest.mark.parametrize('value', ['"hold"', '[""]', '[1]'])
def test_invalid_frozen_config_refuses(tmp_path, value):
    from shantytown.config import load, ConfigError
    (tmp_path / 'shantytown.toml').write_text('[haul]\nfrozen_labels = ' + value)
    with pytest.raises(ConfigError):
        load(tmp_path)


@pytest.mark.parametrize('status', ['open', 'in_progress'])
@pytest.mark.parametrize('listed', [True, False])
def test_config_frozen_id_tend(tmp_path, monkeypatch, status, listed):
    from test_idle_fleet import _hauling_world
    (tmp_path / 'shantytown.toml').write_text(
        '[haul]\nfrozen_items = ["fixture-pinned", "unknown-123.4"]\n')
    ident = 'fixture-pinned' if listed else 'fixture-unlisted'
    row = dict(id=ident, assignee='billy', status=status, labels=[], revision=7)
    before = json.dumps(row, sort_keys=True)
    claims = []
    alerter, panes = _hauling_world(
        tmp_path, monkeypatch, claims=claims,
        ready=[row] if status == 'open' else [],
        in_progress=[row] if status == 'in_progress' else [])
    monkeypatch.setattr("shantytown.feed_check.bd_show", lambda *a, **kw: dict(row))
    logs = []
    alerter._log = logs.append
    alerter.sweep([])
    assert json.dumps(row, sort_keys=True) == before
    if listed:
        assert claims == []
        assert not any(ident in text for _, text in panes.sent)
        assert any(f'{ident} held: frozen_items' in line for line in logs)
        assert any('held items: 1' in line for line in logs)
    else:
        assert not any('held:' in line for line in logs)
        if status == 'open':
            assert any(ident in text for _, text in panes.sent)
            assert claims == [ident]
        else:
            assert claims == []


@pytest.mark.parametrize('value', ['"fixture-1"', '[""]', '[1]', '[" fixture-1"]',
                                   '["fixture 1"]', '["../fixture"]', '["-fixture"]'])
def test_invalid_frozen_items_refuses(tmp_path, value):
    from shantytown.config import load, ConfigError
    (tmp_path / 'shantytown.toml').write_text('[haul]\nfrozen_items = ' + value)
    with pytest.raises(ConfigError, match='frozen_items'):
        load(tmp_path)


def test_config_frozen_id_deferral_never_writes(tmp_path):
    row = _row(labels=[], defer_until=_iso(timedelta(days=-1)), revision=7)
    (tmp_path / 'shantytown.toml').write_text(
        '[haul]\nfrozen_items = ["' + row['id'] + '"]\n')
    h = MechanicalHarness(tmp_path, row)
    before = json.dumps(h.row, sort_keys=True)
    h.alerter.sweep()
    assert h.releases == []
    assert json.dumps(h.row, sort_keys=True) == before
    assert any('held: frozen_items' in line for line in h.logs)


def test_config_frozen_id_object_and_mapping():
    from types import SimpleNamespace
    from shantytown.config import Config
    from shantytown.frozen import is_frozen
    cfg = Config(haul_frozen_items=('fixture-1',))
    for row in ({'id': 'fixture-1'}, SimpleNamespace(id='fixture-1')):
        assert is_frozen(row, config=cfg)
    assert not is_frozen({'id': 'fixture-2'}, config=cfg)
