from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import dream, dream_admission as da, ephemeral, governor as gov


def item(labels=('work-class:dream',)):
    return SimpleNamespace(id='cycle-item', priority=1, labels=labels, assignee='lane')


def verdict(**changes):
    tier = gov.Tier(at=60, min_priority=0)
    return gov.Verdict(reading=gov.Reading(source='stub'), pct=65,
                       tier=tier, engaged=(tier,), **changes)


def decide(**changes):
    args = dict(policy=da.Policy(enabled=True), verdict=verdict(), item=item(),
                label='work-class:dream', lane='lane', live_jobs=[],
                cycles={'cycle-item': {'cycle_id': 'cycle', 'event': 'explicit-request',
                                       'lane': 'lane', 'open': True}})
    args.update(changes)
    return da.decide(**args)


def test_dream_is_admitted_under_p0_floor_and_plain_p1_is_refused():
    assert verdict().admits(item())
    assert decide() == (True, 'admitted as dream class by governor.dream')
    assert da.dispatch(verdict(), item(()), policy=da.Policy(enabled=True),
                       label='work-class:dream', cycles={}, live_jobs=[], lane='lane')[0]


@pytest.mark.parametrize('cycles', [{}, None, {'cycle-item': {}},
    {'other': {'cycle_id': 'cycle', 'event': 'explicit-request', 'lane': 'lane'}}])
def test_label_is_not_provenance(cycles):
    assert decide(cycles=cycles)[0] is False


@pytest.mark.parametrize('v', [verdict(frozen=True), verdict(signal_lost=True),
    replace(verdict(), tier=gov.Tier(at=60, action='drain'),
            engaged=(gov.Tier(at=60, action='drain'),)),
    replace(verdict(), pct=85), replace(verdict(), pct=None),
    replace(verdict(), by_window={'weekly': 86}), replace(verdict(), pct=float('nan'))])
def test_hard_brakes_refuse(v):
    assert decide(verdict=v)[0] is False


def test_concurrent_and_lane_bounds():
    assert decide(live_jobs=[{'item': 'cycle-item'}])[0] is False
    assert decide(live_jobs=None)[0] is False
    assert decide(cycles={key: {'cycle_id': key, 'event': 'lead-stop', 'lane': 'lane'}
                          for key in ('cycle-item', 'second')})[0] is False
    assert decide(lane='other')[0] is False


def test_defaults_off_and_configurable_floor():
    assert decide(policy=da.Policy())[0] is False
    assert decide(policy=da.Policy(enabled=True, allow_below_floor=False))[0] is False
    assert decide(policy=da.Policy(enabled=True, ceiling_pct=70))[0] is True
    assert gov.parse({'dream': {'enabled': True, 'turn_bound': 8}}).dream.turn_bound == 8


@pytest.mark.parametrize('raw', [{'enabled': 1}, {'ceiling_pct': 101},
    {'turn_bound': 0}, {'max_concurrent': True}, {'typo': 1}, []])
def test_invalid_configuration_refused(raw):
    with pytest.raises(gov.GovernorError):
        gov.parse({'dream': raw})


def test_producer_membership_and_counters(tmp_path):
    state = dream.State(tmp_path)
    plan = dream.Plan('lane', 'codex', 35, 'dream', 'code', 'title', 'body', 'dream')
    state.record(plan, 'cycle-item', now=10)
    assert decide(cycles=state.read()['cycles'])[0]
    state.count_admission(True)
    state.count_admission(False)
    import json
    assert json.loads((tmp_path / 'dream-admission-counts.json').read_text()) == {
        'admitted': 1, 'refused': 1}


def test_dream_job_has_no_source_authority():
    assert ephemeral.source_job({'job': 'task'})
    assert not ephemeral.source_job({'job': 'task', 'work_class': 'dream'})


@pytest.mark.parametrize("turns,deadline", [(40, 3700), (0, None)])
def test_real_spawn_gate_binds_dream_bounds_and_refuses_plain_p1(monkeypatch, tmp_path, turns, deadline):
    from shantytown import cli, config
    args = SimpleNamespace(root=tmp_path, _spawn_item_snapshot=item(),
        _spawn_candidate_record=dict(job='task', item='cycle-item', max_turns=turns,
                                     spawned_at=100, deadline=deadline))
    cfg = config.Config()
    cfg = replace(cfg, governor=replace(cfg.governor, dream=da.Policy(enabled=True)))
    state = dream.State(tmp_path)
    state.record(dream.Plan('lane', 'codex', 35, 'dream', 'code', 'title', 'body', 'dream'),
                 'cycle-item', now=10)
    monkeypatch.setattr(cli, '_account_launch_refusal', lambda *a: '')
    monkeypatch.setattr(cli, '_governors', lambda a: (cfg, {'base': object()}))
    monkeypatch.setattr(cli, '_governor_for', lambda *a: ('base',
        SimpleNamespace(evaluate=lambda **kw: verdict()), None))
    monkeypatch.setattr(cli, '_catalog', lambda a: None)
    monkeypatch.setattr(cli, '_tracker', lambda a: SimpleNamespace(
        get=lambda item_id: SimpleNamespace(status='open')))
    card = SimpleNamespace(name='job')
    assert cli._spawn_governor_refusal(args, card) == ''
    assert args._spawn_candidate_record['work_class'] == 'dream'
    assert args._spawn_candidate_record['max_turns'] == 12
    assert args._spawn_candidate_record['deadline'] == 1300
    args._spawn_item_snapshot = item(())
    assert 'P1' in cli._spawn_governor_refusal(args, card)
    args._spawn_item_snapshot = item()
    args._spawn_candidate_record['repo'] = 'owner/repo'
    assert 'without repository authority' in cli._spawn_governor_refusal(args, card)


@pytest.mark.parametrize('missing_table', ['dream', 'governor.dream'])
def test_spawn_with_legacy_config_never_gets_dream_admission(monkeypatch, tmp_path, missing_table):
    from shantytown import cli, config
    cfg = config.Config()
    if missing_table == 'dream':
        cfg = SimpleNamespace(**{k: v for k, v in vars(cfg).items() if k != 'dream'})
    else:
        cfg = replace(cfg, governor=SimpleNamespace(**{
            k: v for k, v in vars(cfg.governor).items() if k != 'dream'}))
    args = SimpleNamespace(root=tmp_path, _spawn_item_snapshot=item(),
        _spawn_candidate_record=dict(job='task'))
    monkeypatch.setattr(cli, '_account_launch_refusal', lambda *a: '')
    monkeypatch.setattr(cli, '_governors', lambda a: (cfg, {'base': object()}))
    monkeypatch.setattr(cli, '_governor_for', lambda *a: ('base',
        SimpleNamespace(evaluate=lambda **kw: verdict()), None))
    monkeypatch.setattr(cli, '_catalog', lambda a: None)
    monkeypatch.setattr(cli, '_tracker', lambda a: None)
    refusal = cli._spawn_governor_refusal(args, SimpleNamespace(name='job'))
    assert ('P1' in refusal if missing_table == 'dream' else refusal == 'governor.dream: disabled')
    assert 'work_class' not in args._spawn_candidate_record


def test_fleet_slot_requires_complete_new_censuses():
    cfg = SimpleNamespace(host_peers={'peer': object()})
    args = SimpleNamespace(_account_governor=SimpleNamespace(
        errors=[], estimates={}, snapshots=[{'dream_jobs': [{'work_class': 'dream'}]}]))
    assert decide(live_jobs=da.fleet_jobs(args, cfg, []))[0] is False
    args._account_governor.snapshots = [{}]
    assert da.fleet_jobs(args, cfg, []) is None


def test_closed_cycles_do_not_hold_lane_and_unknown_status_does(tmp_path):
    state = dream.State(tmp_path)
    plan = dream.Plan('lane', 'codex', 35, 'dream', 'code', 'title', 'body', 'dream')
    state.record(plan, 'old', now=10)
    state.record(plan, 'cycle-item', now=11)
    tracker = SimpleNamespace(get=lambda key: SimpleNamespace(
        status='closed' if key == 'old' else 'open'))
    assert decide(cycles=da.cycle_membership(state, tracker, 'lane'))[0]
    tracker.get = lambda key: SimpleNamespace()
    assert da.cycle_membership(state, tracker, 'lane') is None
