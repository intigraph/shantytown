"""Stranded-mini recovery: merge what can be proven, fence and report the rest."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import mini_dispatch as mini
from shantytown.ephemeral import Refused, remove_workspace
from test_mini_dispatch import Native, settings

NAME = 'eph-task-abc123'


class Registry(Native):
    """Native fake plus the owner listing and the recovery lease verbs."""

    def __init__(self, names=(NAME,)):
        super().__init__()
        self.names = list(names)
        self.listing = {}
        self.lease_code = 0

    def __call__(self, argv, **kwargs):
        verb = argv[2]
        if verb == 'list':
            self.calls.append((verb, argv, kwargs))
            assert not any(key in kwargs['env'] for key in mini.SELECTORS)
            rows = [dict(entry=dict(name=n), state='retired' if self.retired else 'materialized',
                         last_receipt=None) for n in self.names]
            listing = dict(schema='quipu-mini-list/v1', owner='home', log_epoch='home-epoch',
                           registrations=rows, complete=True, truncated=False,
                           total=len(rows), lifecycle_complete=True)
            listing.update(self.listing)
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                dict(outcome='OK', owner='fixture-owner', listing=listing)))
        if verb == 'recover':
            self.calls.append((verb, argv, kwargs))
            if self.lease_code:
                return SimpleNamespace(returncode=self.lease_code, stdout=json.dumps(
                    dict(outcome='REFUSED', error='recovery-fenced')))
            lease = dict(schema='quipu-mini-recovery-lease/v1', owner='home', log_epoch='e',
                         name=argv[argv.index('--name') + 1], principal='fixture-owner',
                         token='secret-token', expires_at=99)
            return SimpleNamespace(returncode=0, stdout=json.dumps(dict(outcome='OK', recovery=lease)))
        if verb == 'hold':
            self.calls.append((verb, argv, kwargs))
            assert argv[argv.index('--lease-token') + 1] == 'secret-token'
            receipt = dict(schema='quipu-mini-recovery-hold/v1', name=argv[argv.index('--name') + 1])
            return SimpleNamespace(returncode=0, stdout=json.dumps(dict(outcome='OK', recovery=receipt)))
        return super().__call__(argv, **kwargs)

    def verbs(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def stranded(tmp_path):
    native = Registry()
    rec = dict(name=NAME, item='fixture-item')
    mini.enroll(tmp_path, rec, settings(), run=native)
    native.calls.clear()
    return tmp_path, rec, native


def test_stranded_mini_merges_and_retires_on_verified_receipt(stranded):
    root, _rec, native = stranded
    reports = []
    (finding,) = mini.recover(root, settings(), live=set(), report=reports.append, run=native)
    assert finding['outcome'] == 'retired' and finding['merge_id'] == 'merge'
    assert native.verbs() == ['list', 'status', 'merge', 'receipt', 'retire', 'status']
    assert reports == []
    # Retired registrations are done: the next pass only lists.
    native.calls.clear()
    assert mini.recover(root, settings(), live=set(), run=native) == []
    assert native.verbs() == ['list']


def test_live_owner_is_never_touched(stranded):
    root, _rec, native = stranded
    assert mini.recover(root, settings(), live={NAME}, run=native) == []
    assert native.verbs() == ['list']


def test_held_merge_is_fenced_retained_and_reported_once(stranded):
    root, rec, native = stranded
    native.held = True
    reports = []
    def report(finding):
        reports.append(finding)
        return True
    (finding,) = mini.recover(root, settings(), live=set(), report=report, run=native)
    assert finding['outcome'] == 'held' and finding['reported'] is True
    assert native.verbs() == ['list', 'status', 'merge', 'recover', 'hold']
    assert not native.retired
    assert reports[0]['held']['holds'][0]['ours'] == ['assigned']
    assert 'Held rows' in mini.finding_text(reports[0])
    record = json.loads((root / 'minis' / NAME / 'recovery.json').read_text())
    assert record['phase'] == 'held' and 'secret-token' not in json.dumps(record)
    assert (root / 'minis' / NAME / 'journal.json').exists()
    assert mini.unmerged(root, rec)
    native.calls.clear()
    (again,) = mini.recover(root, settings(), live=set(), report=report, run=native)
    assert again['outcome'] == 'held'
    assert native.verbs() == ['list']
    assert len(reports) == 1


def test_undelivered_report_is_retried_next_pass(stranded):
    root, _rec, native = stranded
    native.held = True
    assert mini.recover(root, settings(), live=set(), report=lambda f: False,
                        run=native)[0]['reported'] is False
    delivered = []
    mini.recover(root, settings(), live=set(), report=lambda f: delivered.append(f) or True, run=native)
    assert len(delivered) == 1
    assert native.verbs().count('recover') == 1


@pytest.mark.parametrize('change', [dict(complete=False), dict(truncated=True), dict(total=5),
                                    dict(schema='foreign/v2')])
def test_partial_or_foreign_listing_recovers_nothing(stranded, change):
    root, _rec, native = stranded
    native.listing = change
    with pytest.raises(Refused, match='listing'):
        mini.recover(root, settings(), live=set(), run=native)
    assert native.verbs() == ['list']


def test_lost_journal_is_fenced_and_foreign_names_untouched(tmp_path):
    native = Registry(names=[NAME, 'crew-writer'])
    findings = mini.recover(tmp_path, settings(), live=set(), report=lambda f: True, run=native)
    by_name = {f['name']: f for f in findings}
    assert by_name[NAME]['outcome'] == 'held' and by_name[NAME]['journal'] == 'missing'
    assert by_name['crew-writer']['outcome'] == 'foreign'
    assert [argv[argv.index('--name') + 1] for verb, argv, _ in native.calls
            if verb in ('recover', 'hold')] == [NAME, NAME]
    assert 'merge' not in native.verbs()


def test_another_recoverer_holding_the_fence_is_left_alone(stranded):
    root, _rec, native = stranded
    native.held = True
    native.lease_code = 44
    reports = []
    (finding,) = mini.recover(root, settings(), live=set(), report=reports.append, run=native)
    assert finding['outcome'] == 'fenced-elsewhere'
    assert 'hold' not in native.verbs() and reports == []


def test_disabled_policy_never_lists(tmp_path):
    assert mini.recover(tmp_path, dict(enabled=False), live=set(),
                        run=lambda *a, **k: pytest.fail('disabled')) == []


def test_worktree_cleanup_keeps_an_unmerged_mini_file(tmp_path):
    workspace = tmp_path / 'worktree'
    workspace.mkdir()
    (tmp_path / 'minis' / NAME).mkdir(parents=True)
    journal = tmp_path / 'minis' / NAME / 'journal.json'
    journal.write_text(json.dumps(dict(phase='held')))
    rec = dict(name=NAME, workspace=str(workspace), worktree_of=str(tmp_path / 'source'),
               mini=dict(file=str(workspace / 'state' / (NAME + '.db'))))
    def git(*args):
        pytest.fail('cleanup must refuse before touching the worktree')
    assert remove_workspace(rec, tmp_path, git=git).startswith('kept (unmerged mini proposals)')
    assert workspace.exists()
    journal.write_text(json.dumps(dict(phase='retired')))
    assert not mini.unmerged(tmp_path, rec)
    journal.unlink()
    assert mini.unmerged(tmp_path, rec)    # unreadable custody is never "nothing to keep"
    assert not mini.unmerged(tmp_path, dict(name=NAME))


def test_tend_reports_a_held_mini_to_the_jobs_lead(tmp_path, monkeypatch):
    from shantytown import cli, config, ephemeral
    native = Registry()
    native.held = True
    rec = dict(name=NAME, item='fixture-item')
    mini.enroll(tmp_path, rec, settings(), run=native)
    cfg = SimpleNamespace(ephemeral=SimpleNamespace(mini=settings()))
    monkeypatch.setattr(config, 'load_or_default', lambda root: (cfg, None))
    monkeypatch.setattr(ephemeral, 'records', lambda root: [dict(name=NAME, administrator='lead-a')])
    monkeypatch.setattr(ephemeral, 'live', lambda root: [])
    monkeypatch.setattr(cli, '_spawn_administrator', lambda files, cfg: ('admin-b', True))
    sent = []
    class Events:
        def __init__(self, path):
            pass
        def persist(self, **kwargs):
            sent.append(kwargs)
    monkeypatch.setattr(cli, 'FilesEvents', Events)
    a = SimpleNamespace(root=str(tmp_path))
    (line,) = cli._spawn_mini_recovery(a, run=native)
    assert 'NOT admitted' in line
    (event,) = sent
    assert event['to'] == 'lead-a' and event['key'] == f'mini-stranded:{NAME}'
    assert 'assigned' in event['detail']
    assert cli._spawn_mini_recovery(a, dry_run=True) == ['would recover stranded minis with no live job']


def test_recovery_skips_held_unbound_journal(stranded):
    root, rec, native = stranded
    path = root / 'minis' / NAME / 'journal.json'
    journal = json.loads(path.read_text())
    journal.update(phase='held-unbound', base='UNBOUND', merge='held')
    mini._save(path, journal)
    assert mini.recover(root, settings(), live=set(), run=native) == []
    assert native.verbs() == ['list']


def test_recovery_skips_native_standalone_listing(tmp_path):
    def native(argv, **kwargs):
        assert argv[2] == 'list'
        return SimpleNamespace(returncode=0, stdout=json.dumps(dict(
            outcome='OK', owner='fixture-owner', base='UNBOUND',
            listing=[dict(name=NAME, owner='fixture-owner', store_id='mini', log_epoch='epoch')])) )
    assert mini.recover(tmp_path, settings(), live=set(), run=native) == []
