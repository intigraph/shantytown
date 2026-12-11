"""Native adapter fakes exercise admission and lost acknowledgements, not merge logic."""
import json
from types import SimpleNamespace

import pytest

from shantytown import mini_dispatch as mini
from shantytown.config import Ephemeral, _ephemeral, ConfigError
from shantytown.ephemeral import Refused


def settings():
    return dict(enabled=True, owner='fixture-owner', directory='/private/minis',
                writable=['urn:renamed:board'], references=['urn:renamed:reference'])


def identity(name):
    return dict(store_id=name, log_epoch=name + '-epoch')


def native_descriptor(name):
    return dict(schema='quipu-mini-descriptor/v1', outcome='OK', fork_name=name,
                owner='fixture-owner', home=identity('home'), mini=identity('mini'),
                base=dict(local_tx=7, catalog_revision=2, owner_generation=3,
                          policy_revision='policy', digest='base', shapes_hash='shapes'),
                writable=[dict(iri='urn:renamed:board', pinned_tx=7)],
                references=[dict(iri='urn:renamed:reference', owner_store_id='home', pinned_tx=7)],
                mini_head=dict(identity('mini'), tx=1), merged_head=None, holds=None,
                remainder=None, merge_id=None, receipt=None, error=None)


class Native:
    def __init__(self):
        self.calls = []
        self.held = False
        self.lost = False
        self.retired = False
        self.foreign = False
        self.pending = False
        self.fenced = True
        self.descriptor = native_descriptor('eph-task-abc123')

    def __call__(self, argv, **kwargs):
        verb = argv[2]
        self.calls.append((verb, argv, kwargs))
        assert not any(key in kwargs['env'] for key in mini.SELECTORS)
        if verb == 'register':
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.descriptor))
        value = dict(schema='quipu-mini-result/v1', verb=verb, outcome='OK',
                     fork_name=self.descriptor['fork_name'], owner='fixture-owner',
                     descriptor=self.descriptor, mini_head=dict(identity('mini'), tx=2),
                     holds=[], remainder=None, merge_id='merge', receipt=None,
                     retirement=None, state=dict(registry='open', mini_fenced=False))
        if verb == 'merge':
            if self.lost:
                raise TimeoutError('lost acknowledgement')
            if self.held:
                value.update(outcome='HELD', holds=[dict(subject='urn:item', predicate='urn:status',
                                                       base=['open'], ours=['assigned'], theirs=['closed'])])
        if verb == 'receipt':
            value['descriptor'] = dict(self.descriptor, outcome='UNKNOWN', mini_head=None)
            value['mini_head'] = None
            value['receipt'] = dict(merge_id='merge', incoming='mini@mini-epoch#2', held=0,
                                    rows=[], receive_tx=[8], decide_tx=[9], carried=None)
            if self.foreign:
                value['receipt']['incoming'] = 'foreign@epoch#2'
            if self.pending:
                value['remainder'] = dict(held=1)
        if verb == 'retire':
            self.retired = True
        if self.retired:
            value.update(state=dict(registry='retired', mini_fenced=self.fenced),
                         retirement=dict(name=self.descriptor['fork_name'], store_id='mini',
                                         last_merge='merge', fenced_head=2))
        return SimpleNamespace(returncode=0, stdout=json.dumps(value))


@pytest.fixture
def enrolled(tmp_path):
    rec = dict(name='eph-task-abc123', item='fixture-item')
    native = Native()
    mini.enroll(tmp_path, rec, settings(), run=native)
    return tmp_path, rec, native


def test_default_off_never_calls_native(tmp_path):
    assert Ephemeral().mini == {}
    assert mini.enroll(tmp_path, {}, {}, run=lambda *a, **k: pytest.fail('disabled')) is None
    assert not (tmp_path / 'minis').exists()


@pytest.mark.parametrize('change', [dict(enabled='yes'), dict(owner='../home'),
                                    dict(directory='relative'), dict(writable=[]),
                                    dict(references=['urn:renamed:board']), dict(unrecognized=True)])
def test_invalid_configuration_refuses(change):
    with pytest.raises(ConfigError):
        _ephemeral('config', {'mini': dict(settings(), **change)})


def test_enrollment_and_handoff(enrolled):
    root, rec, native = enrolled
    assert [c[0] for c in native.calls] == ['register']
    binding = rec['mini']
    assert binding['identity'] == identity('mini')
    assert binding['base']['local_tx'] == 7
    assert root not in __import__('pathlib').Path(binding['file']).parents
    assert 'LOCAL PROPOSALS' in mini.proposal_instructions(rec)
    assert '--mini-descriptor' in mini.proposal_instructions(rec)
    with pytest.raises(Refused):
        mini.enroll(root, rec, settings(), run=native)
    assert len(native.calls) == 1


@pytest.mark.parametrize('field,value', [('schema', 'foreign/v2'), ('fork_name', 'foreign'),
                                       ('mini', identity('home')), ('writable', []),
                                       ('references', []), ('base', None)])
def test_foreign_partial_descriptor_retains_registration(tmp_path, field, value):
    rec = dict(name='eph-task-abc123', item='fixture-item')
    native = Native()
    native.descriptor[field] = value
    with pytest.raises(Refused):
        mini.enroll(tmp_path, rec, settings(), run=native)
    journal = json.loads((tmp_path / 'minis' / rec['name'] / 'journal.json').read_text())
    assert journal['phase'] == 'registration-unknown'
    assert [c[0] for c in native.calls] == ['register']


def test_merge_receipt_then_retirement(enrolled):
    root, rec, native = enrolled
    result = mini.settle(root, rec, run=native)
    assert result['phase'] == 'retired'
    assert [c[0] for c in native.calls] == ['register', 'status', 'merge', 'receipt', 'retire', 'status']
    assert mini.settle(root, rec, run=native) == result
    assert len(native.calls) == 6


def test_atomic_hold_is_retained_without_retirement(enrolled):
    root, rec, native = enrolled
    native.held = True
    result = mini.settle(root, rec, run=native)
    assert result['phase'] == 'held'
    assert result['holds'][0]['ours'] == ['assigned']
    assert not native.retired
    assert (root / 'minis' / rec['name'] / 'descriptor.json').exists()


def test_lost_merge_reply_reconciles_without_resend(enrolled):
    root, rec, native = enrolled
    native.lost = True
    assert mini.settle(root, rec, run=native)['phase'] == 'retired'
    assert [c[0] for c in native.calls].count('merge') == 1


@pytest.mark.parametrize('attribute', ['foreign', 'pending'])
def test_bad_receipt_cannot_retire(enrolled, attribute):
    root, rec, native = enrolled
    setattr(native, attribute, True)
    assert mini.settle(root, rec, run=native)['phase'] == 'unknown'
    assert not native.retired


def test_unproven_fence_is_unknown(enrolled):
    root, rec, native = enrolled
    native.fenced = False
    assert mini.settle(root, rec, run=native)['phase'] == 'unknown'


def test_isolated_enrollment_fails_before_effect(tmp_path):
    with pytest.raises(Refused, match='projection'):
        mini.enroll(tmp_path, dict(uid_binding={}, name='eph-task-abc123', item='fixture-item'),
                    settings(), run=lambda *a, **k: pytest.fail('not admitted'))


def test_home_environment_removes_selectors_without_mutating_parent():
    env = dict(SD_MINI='foreign.db', SD_MINI_DESCRIPTOR='foreign.json', PATH='/bin')
    assert mini.home_environment(env) == dict(PATH='/bin')
    assert env['SD_MINI'] == 'foreign.db'


@pytest.mark.parametrize('held', [False, True])
def test_spawn_publishes_binding_before_launch(store, monkeypatch, held):
    from shantytown import cli, ephemeral, plate_publish
    from test_ephemeral import _st
    root, panes, launched = store
    with (root / 'shantytown.toml').open('a') as stream:
        stream.write('\n[ephemeral.mini]\nenabled = true\nowner = "fixture-owner"\n'
                     'directory = "/private/minis"\nwritable = ["urn:renamed:board"]\n'
                     'references = ["urn:renamed:reference"]\n')
    native = UnboundNative() if held else Native()
    if held:
        config = (root / 'shantytown.toml').read_text()
        config = config.replace('references = ["urn:renamed:reference"]',
                                'references = []\nmerge = "held"')
        (root / 'shantytown.toml').write_text(config)
    enroll = mini.enroll
    def enrolled(root, rec, policy):
        native.descriptor['fork_name'] = rec['name']
        return enroll(root, rec, policy, run=native)
    monkeypatch.setattr(mini, 'enroll', enrolled)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    (rec,) = ephemeral.records(root)
    data = json.loads(plate_publish.plate_path(root, rec['name']).read_text())
    assert data['mini']['identity'] == identity('mini')
    if held:
        assert data['mini']['base'] == 'UNBOUND'
    assert [c[0] for c in native.calls] == ['register']
    assert launched


from test_ephemeral import store  # noqa: E402, F401


def held_settings():
    return dict(settings(), merge='held', references=[])


class UnboundNative(Native):
    def __init__(self):
        super().__init__()
        self.descriptor.update(home=None, base='UNBOUND', state='unbound',
                               writable=settings()['writable'], references=[])
        self.status_state = dict(registry='unbound', mini_fenced=False)

    def __call__(self, argv, **kwargs):
        assert argv[2] in ('register', 'status'), 'held proposals must never merge or retire'
        result = super().__call__(argv, **kwargs)
        value = json.loads(result.stdout)
        if argv[2] == 'status':
            value['state'] = self.status_state
            value['descriptor']['mini_head'] = value['mini_head']
        return SimpleNamespace(returncode=result.returncode, stdout=json.dumps(value))


def test_held_enrollment_and_stop_retain_unbound_head(tmp_path):
    native = UnboundNative()
    rec = dict(name='eph-task-abc123', item='fixture-item')
    mini.enroll(tmp_path, rec, held_settings(), run=native)
    assert rec['mini']['base'] == 'UNBOUND'
    assert 'UNBOUND' in mini.proposal_instructions(rec)
    result = mini.settle(tmp_path, rec, run=native)
    assert result['phase'] == 'held-unbound'
    assert result['selected_head'] == dict(identity('mini'), tx=2)
    assert result['status']['state']['mini_fenced'] is False
    assert json.loads((tmp_path / 'minis' / rec['name'] / 'journal.json').read_text()) == result
    assert mini.settle(tmp_path, rec, run=native) == result
    assert [c[0] for c in native.calls] == ['register', 'status']
    assert mini.unmerged(tmp_path, rec)


@pytest.mark.parametrize('state', [{}, dict(registry='unbound', mini_fenced=None),
                                   dict(registry='retired', mini_fenced=True)])
def test_held_status_must_prove_registry_and_fence(tmp_path, state):
    native = UnboundNative()
    rec = dict(name='eph-task-abc123', item='fixture-item')
    mini.enroll(tmp_path, rec, held_settings(), run=native)
    native.status_state = state
    assert mini.settle(tmp_path, rec, run=native)['phase'] == 'unknown'
    assert [c[0] for c in native.calls] == ['register', 'status']


@pytest.mark.parametrize('change', [dict(merge='automatic'), dict(merge=True),
                                    dict(merge='held', typo=True)])
def test_held_config_refuses_invalid_mode_and_unknown_keys(change):
    with pytest.raises(ConfigError):
        _ephemeral('config', {'mini': dict(held_settings(), **change)})


def test_unbound_descriptor_requires_explicit_held_mode(tmp_path):
    native = UnboundNative()
    with pytest.raises(Refused):
        mini.enroll(tmp_path, dict(name='eph-task-abc123', item='fixture-item'),
                    dict(settings(), references=[]), run=native)
    assert [c[0] for c in native.calls] == ['register']


@pytest.mark.parametrize('cause,verdict', [('report', 'done'), ('stop', 'failed')])
def test_held_finish_preserves_job_verdict(tmp_path, monkeypatch, cause, verdict):
    from shantytown import ephemeral
    from shantytown.events import FilesEvents
    from test_ephemeral import _rec, NOW
    rec = _rec(tmp_path, name='eph-task-abc123')
    native = UnboundNative()
    mini.enroll(tmp_path, rec, held_settings(), run=native)
    ephemeral.write(tmp_path, rec)
    settle = mini.settle
    monkeypatch.setattr(mini, 'settle', lambda root, record: settle(root, record, run=native))
    result, _ = ephemeral.finish(
        tmp_path, rec['name'], verdict, 'job finished', cause,
        persist_event=FilesEvents(tmp_path / 'events').persist, comment=lambda *a: None,
        schedule_teardown=lambda n: None, now=NOW)
    assert result['result']['verdict'] == verdict
    assert ('merge held: proposals retained in mini eph-task-abc123 at head mini@mini-epoch#2'
            in result['result']['summary'])
    assert result['mini_outcome']['phase'] == 'held-unbound'
    assert [c[0] for c in native.calls] == ['register', 'status']
