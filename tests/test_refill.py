"""Natural refill selects work; normal dispatch retains every write gate."""
import json
from types import SimpleNamespace as NS
import pytest
from shantytown import feed_check
from shantytown.refill import Refiller, ordered, from_cli, metrics
from shantytown.answer import Answer
from shantytown.triage import Action


def row(ident, **kw):
    return dict(id=ident, title=ident, priority=1, status='open', labels=[]) | kw


def feeder(tmp_path, monkeypatch, rows, *, active=(), free=('a', 'b'), preview=None, dispatch=None):
    monkeypatch.setattr(feed_check, 'free_feedable_workers', lambda *a, **k: list(free))
    monkeypatch.setattr(feed_check, 'haul_hold_reason', lambda *a: '')
    calls = []
    def send(item, worker):
        calls.append((item, worker))
        return 0
    f = Refiller(tmp_path, None, None, None, snapshot=lambda: (rows, list(active)),
                 preview=preview or (lambda *a: True), dispatch=dispatch or send,
                 log=lambda *a: None, clock=lambda: 1000)
    return f, calls


@pytest.mark.parametrize('free,pending,expected_snapshots', [
    ([], {}, 0), (['a'], {}, 1),
    ([], {'a': {'item': 'reserved', 'at': 1}}, 1),
])
def test_snapshot_requires_capacity_or_pending_intents(
        tmp_path, monkeypatch, free, pending, expected_snapshots):
    f, calls = feeder(tmp_path, monkeypatch, [row('new')], free=free)
    directory = tmp_path / 'refill'
    directory.mkdir()
    (directory / 'state.json').write_text(json.dumps({'pending': pending}))
    snapshots = []
    f.snapshot = lambda: (snapshots.append(True) or [row('new')], [])
    f.sweep()
    assert len(snapshots) == expected_snapshots
    assert calls == ([('new', 'a')] if free else [])
    state = json.loads((directory / 'state.json').read_text())
    assert state['pending'] == pending
    if not expected_snapshots:
        assert state['skipped'] == 'no-free-members'
        assert 'split' not in state
        assert 'st_refill_observation_known 0' in metrics(tmp_path, 1000)
        assert 'st_refill_owned_queue_idle_seconds' not in metrics(tmp_path, 1000)


def test_skipped_tick_clears_stale_metrics_and_resumes_when_capacity_returns(tmp_path, monkeypatch):
    free = ['a']
    f, calls = feeder(tmp_path, monkeypatch, [row('owned', assignee='a')], free=free)
    f.sweep()
    free.clear()
    f.sweep()
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert state['observations'] == state['waiting'] == state['lap'] == {}
    assert 'split' not in state
    assert json.loads((tmp_path / 'refill/observations.jsonl').read_text().splitlines()[-1])[
        'skipped'] == 'no-free-members'
    free.append('a')
    f.sweep()
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert 'skipped' not in state and 'split' in state
    assert 'st_refill_observation_known 1' in metrics(tmp_path, 1000)


def test_cli_no_capacity_makes_no_tracker_queries(tmp_path, monkeypatch):
    from shantytown import cli, fleet, refill
    def unexpected(*args, **kwargs):
        pytest.fail('no board, preview, dispatch or alert read expected')
    monkeypatch.setattr(feed_check, 'free_feedable_workers', lambda *a, **kw: [])
    monkeypatch.setattr(fleet, 'collect', lambda peers: [])
    monkeypatch.setattr(feed_check, 'tend_ready', unexpected)
    monkeypatch.setattr(feed_check, 'tend_active', unexpected)
    monkeypatch.setattr(cli, '_tracker', unexpected)
    monkeypatch.setattr(cli, '_cmd_go', unexpected)
    assert from_cli(NS(root=tmp_path), None, None, None,
                    NS(host_peers={}), log=lambda *a: None) == []


def test_empty_and_blocked_plates_are_refilled_without_admin_message(tmp_path, monkeypatch):
    rows = [row('first'), row('second')]
    blocked = row('blocked', assignee='a', labels=['blocked:external'])
    f, calls = feeder(tmp_path, monkeypatch, rows, active=[blocked])
    assert f.sweep() == ['a', 'b']
    assert calls == [('first', 'a'), ('second', 'b')]


def test_existing_ready_or_active_work_is_haul_not_a_competing_dispatch(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('owned', assignee='a'), row('new')],
                      active=[row('running', assignee='b')])
    assert f.sweep() == [] and not calls


def test_order_and_structured_gates_do_not_invent_ready_work():
    candidates = [row('later'), row('urgent', priority=0),
                  row('blocked', labels=['blocked:external']),
                  row('human', title='ASK operator: choose'),
                  row('owned', assignee='other'), row('parked', labels=['parked:gate']),
                  row('deferred', defer_until='2099-01-01'), row('epic', issue_type='epic')]
    assert [r['id'] for r in ordered(candidates)] == ['urgent', 'later']


def test_per_worker_preview_can_skip_ineligible_review_without_starving_authoring(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('review'), row('author')],
        free=['claude'], preview=lambda item, worker: item != 'review')
    assert f.sweep() == ['claude'] and calls == [('author', 'claude')]


def test_hold_is_rechecked_before_any_dispatch(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('new')])
    monkeypatch.setattr(feed_check, 'haul_hold_reason', lambda *a: 'gaming')
    assert f.sweep() == [] and not calls


def test_indeterminate_send_reserves_both_worker_and_item_across_ticks(tmp_path, monkeypatch):
    calls = []
    def uncertain(item, worker):
        calls.append((item, worker))
        raise TimeoutError('could already be delivered')
    f, _ = feeder(tmp_path, monkeypatch, [row('new')], dispatch=uncertain)
    assert f.sweep() == []
    assert f.sweep() == []
    assert calls == [('new', 'a')]
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert state['pending']['a']['item'] == 'new'


def test_failed_snapshot_is_not_an_empty_plate_or_permission_to_dispatch(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('new')])
    f.snapshot = lambda: (_ for _ in ()).throw(TimeoutError())
    assert f.sweep() == [] and not calls


def test_fresh_dispatch_refusal_does_not_send_a_second_item_to_same_worker(tmp_path, monkeypatch):
    calls = []
    f, _ = feeder(tmp_path, monkeypatch, [row('one'), row('two')], free=['a'],
                  dispatch=lambda i, w: (calls.append((i, w)) or 1))
    assert f.sweep() == [] and calls == [('one', 'a')]
    assert json.loads((tmp_path / 'refill/state.json').read_text())['pending'] == {}


@pytest.mark.parametrize('remote_owned,peer_error', [(False, False), (True, False), (False, True)])
def test_cli_adapter_reads_observed_owners_and_uses_normal_dispatch(tmp_path, monkeypatch,
                                                                  remote_owned, peer_error):
    from shantytown import cli, fleet, refill
    reg = NS(all=lambda: Answer.complete_read([NS(name='local')], how='fixture'),
             get=lambda name: NS(name=name, retired=False))
    monkeypatch.setattr(feed_check, 'free_feedable_workers', lambda *a, **kw: ['local'])
    monkeypatch.setattr(feed_check, 'haul_hold_reason', lambda *a: '')
    monkeypatch.setattr(fleet, 'collect', lambda peers: [dict(host='peer',
        error='unavailable' if peer_error else None, agents=[] if peer_error else [
            dict(name='remote', live=True, work='idle', state='up', role='worker')])])
    owners_read = []
    def ready(root, registry, owners):
        owners_read.append(set(owners))
        return [row('one'), row('two')]
    def active(root, registry, *, owners):
        owners_read.append(set(owners))
        return [row('owned', assignee='remote', status='in_progress')] if remote_owned else []
    monkeypatch.setattr(feed_check, 'tend_ready', ready)
    monkeypatch.setattr(feed_check, 'tend_active', active)
    monkeypatch.setattr(cli, '_tracker', lambda a: NS(get=lambda ident:
        NS(id=ident, status='open', assignee='', defer_until=None, labels=[])))
    monkeypatch.setattr(cli, '_wire', lambda a: NS(triage=lambda *args: NS(action=Action.NUDGE)))
    calls = []
    def go(args):
        calls.append((args.item, args.agent, args.dry_run))
        assert not args.reassign and not args.quipu_node and args.no_graph_context
        return 0
    monkeypatch.setattr(cli, '_cmd_go', go)
    monkeypatch.setattr(refill, 'report', lambda *a, **kw: None)
    result = from_cli(NS(root=tmp_path), reg, None, None, NS(host_peers={}), log=lambda *a: None)
    expected_owners = {'local'} if peer_error else {'local', 'remote'}
    assert owners_read == [expected_owners, expected_owners]
    assert calls[0] == ('one', 'local', False)
    if remote_owned or peer_error:
        assert result == ['local'] and len(calls) == 1
    else:
        assert result == ['local', 'remote']
        assert calls[1:] == [('two', 'remote', True), ('two', 'remote', False)]
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert state['coverage'] is not peer_error


def test_metrics_preserve_unknown_and_distinguish_owned_queue_from_eligibility(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('owned', assignee='a')], free=['a'])
    f.sweep()
    f.clock = lambda: 2000
    f.sweep()
    output = metrics(tmp_path, 2000)
    assert 'st_refill_owned_queue_idle_seconds 1000' in output
    assert 'st_refill_idle_eligible_seconds' not in output
    assert 'st_refill_observation_known 1' in output
    assert 'st_refill_observation_known 0' in metrics(tmp_path, 3000)
    f.snapshot = lambda: (_ for _ in ()).throw(TimeoutError())
    f.sweep()
    assert 'st_refill_observation_known 0' in metrics(tmp_path, 2000)


def test_regression_alert_uses_existing_changed_digest_path(tmp_path, monkeypatch):
    from shantytown import creel_advisory, refill
    reports = []
    class Alerter:
        def __init__(self, *a, **kw):
            assert kw['filename'] == 'auto_refill.json'
        def sweep(self, advice):
            reports.append(advice['fleet'])
    monkeypatch.setattr(creel_advisory, 'Alerter', Alerter)
    f, calls = feeder(tmp_path, monkeypatch, [row('new')], free=['a'],
        preview=lambda *a: (_ for _ in ()).throw(TimeoutError()))
    f.sweep()
    refill.report(tmp_path, None, None)
    assert reports[-1].failure and reports[-1].key == 'a'
    assert 'st_refill_observation_known 0' in metrics(tmp_path, 1000)
    f.preview = lambda *a: True
    f.sweep()
    refill.report(tmp_path, None, None)
    assert not reports[-1].failure and reports[-1].key == 'clear'


def test_slow_complete_snapshot_cannot_consume_the_dispatch_selection_budget(tmp_path, monkeypatch):
    from shantytown import refill
    now = [0]
    monkeypatch.setattr(refill.time, 'monotonic', lambda: now[0])
    f, calls = feeder(tmp_path, monkeypatch, [row('new')], free=['a'])
    def snapshot():
        now[0] += 60
        return [row('new')], []
    f.snapshot = snapshot
    assert f.sweep() == ['a'] and calls == [('new', 'a')]


def test_slow_unknown_worker_does_not_starve_next_member_on_next_tick(tmp_path, monkeypatch):
    from shantytown import refill
    now = [0]
    monkeypatch.setattr(refill.time, 'monotonic', lambda: now[0])
    def preview(item, worker):
        if worker == 'a':
            now[0] += 60
            raise TimeoutError()
        return True
    f, calls = feeder(tmp_path, monkeypatch, [row('new')], preview=preview)
    assert f.sweep() == [] and not calls
    assert f.sweep() == ['b'] and calls == [('new', 'b')]


def test_held_owned_queue_is_not_reported_as_a_late_idle_queue(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('owned', assignee='a')], free=['a'])
    monkeypatch.setattr(feed_check, 'haul_hold_reason', lambda *a: 'media')
    f.sweep()
    f.clock = lambda: 3000
    f.sweep()
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert state['waiting'] == {} and state['observations']['a']['state'] == 'held'
    assert not calls


def _slow_reviews(monkeypatch, now, seconds=24):
    from shantytown import refill
    monkeypatch.setattr(refill.time, 'monotonic', lambda: now[0])
    visits = []
    def preview(item, worker):
        visits.append(item)
        now[0] += seconds
        return item.startswith('z-author')
    return preview, visits


def test_slow_ineligible_prefix_cannot_starve_a_later_eligible_candidate(tmp_path, monkeypatch):
    # Review az0 on PR434: two readable 24s previews of Codex-only reviews used
    # the whole 45s budget on every tick, so the authoring task was never seen.
    now = [0]
    preview, visits = _slow_reviews(monkeypatch, now)
    f, calls = feeder(tmp_path, monkeypatch, [row('r1'), row('r2'), row('z-author')],
                      free=['claude'], preview=preview)
    assert f.sweep() == [] and visits == ['r1', 'r2'] and not calls
    assert f.sweep() == ['claude'] and calls == [('z-author', 'claude')]
    assert visits == ['r1', 'r2', 'z-author']


def test_lap_memory_keeps_priority_order_for_new_work_and_resets_after_a_full_lap(tmp_path, monkeypatch):
    now = [0]
    preview, visits = _slow_reviews(monkeypatch, now)
    rows = [row('r1'), row('r2'), row('r3')]
    f, calls = feeder(tmp_path, monkeypatch, rows, free=['claude'], preview=preview)
    f.sweep()                                   # r1, r2 judged; budget spent
    rows.insert(0, row('urgent', priority=0))   # new higher-priority work arrives
    f.sweep()                                   # urgent first, then r3: lap complete
    assert visits == ['r1', 'r2', 'urgent', 'r3']
    f.sweep()                                   # a new lap starts from the top
    assert visits[4:] == ['urgent', 'r1']
    assert not calls


def test_long_ineligible_prefix_at_tend_cadence_still_reaches_the_tail(tmp_path, monkeypatch):
    # Review az0 R1: with a per-entry age limit, a 26+ item prefix re-expired its
    # head before the scan reached the tail, and the tail starved again.
    now = [0]
    preview, visits = _slow_reviews(monkeypatch, now)
    rows = [row(f'r{i:02}') for i in range(1, 41)] + [row('z-author')]
    clock = [1000]
    f, calls = feeder(tmp_path, monkeypatch, rows, free=['claude'], preview=preview)
    f.clock = lambda: clock[0]
    for tick in range(60):
        clock[0] = 1000 + tick * 300
        if f.sweep():
            break
    assert calls == [('z-author', 'claude')]
    assert tick == 20                           # 2 previews per 45 s tick, 41 candidates
    assert len(visits) == len(set(visits)) == 41  # no candidate re-read within the lap


def test_lap_memory_is_cleared_by_a_dispatch_attempt_and_pruned_to_live_candidates(tmp_path, monkeypatch):
    now = [0]
    preview, visits = _slow_reviews(monkeypatch, now)
    rows = [row('r1'), row('r2'), row('z-author')]
    f, calls = feeder(tmp_path, monkeypatch, rows, free=['claude'], preview=preview)
    f.sweep()
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert sorted(state['lap']['claude']) == ['r1', 'r2']
    rows.remove(rows[0])                        # r1 left the ready projection
    f.sweep()
    assert calls == [('z-author', 'claude')]
    state = json.loads((tmp_path / 'refill/state.json').read_text())
    assert state['lap'] == {}


# aegis-6vto.6: 20/60/20 capacity split (Now / Next / Later) in pool refill.
from shantytown.refill import quotas, occupancy, lane_sequence, lane


@pytest.mark.parametrize('n,expected', [
    (0, (0, 0, 0)), (1, (1, 0, 0)), (2, (1, 1, 0)), (3, (1, 1, 1)), (4, (1, 2, 1)),
    (5, (1, 3, 1)), (8, (2, 4, 2)), (10, (2, 6, 2))])
def test_quotas_reserve_about_20_60_20_and_always_one_now_slot(n, expected):
    q = quotas(n)
    assert (q['now'], q['next'], q['later']) == expected and sum(q.values()) == n


def test_lane_parse_is_case_insensitive_and_unknown_is_unlaned():
    assert [lane(row('x', lane=v)) for v in ('Now', ' later ', 'next', 'soon', None, 3)] == \
        ['now', 'later', 'next', '', '', '']


def test_unlaned_board_keeps_todays_order_exactly():
    rows = ordered([row('b', priority=2), row('a', priority=0), row('c', priority=1)])
    seq = lane_sequence(rows, quotas(5), dict(now=0, next=0, later=0))
    assert [r['id'] for _, r in seq] == [r['id'] for r in rows] == ['a', 'c', 'b']
    assert {name for name, _ in seq} == {'next'}


def test_now_preempts_next_only_up_to_its_share(tmp_path, monkeypatch):
    rows = [row('next1', priority=0, lane='next'), row('now1', priority=3, lane='now'),
            row('now2', priority=3, lane='now')]
    f, calls = feeder(tmp_path, monkeypatch, rows, free=('a', 'b', 'c', 'd', 'e'))
    f.sweep()
    # 5 members -> one Now slot: one Now item, then Next, then the second Now.
    assert calls == [('now1', 'a'), ('next1', 'b'), ('now2', 'c')]
    split = json.loads((tmp_path / 'refill/state.json').read_text())['split']
    assert split['quota'] == dict(now=1, next=3, later=1)
    assert split['served'] == dict(now=2, next=1, later=0) and split['now_dry'] == 0


def test_busy_now_member_fills_the_share_so_free_member_takes_next(tmp_path, monkeypatch):
    rows = [row('now2', lane='now'), row('next1', lane='next')]
    busy = row('now1', status='in_progress', assignee='x', lane='now')
    f, calls = feeder(tmp_path, monkeypatch, rows, active=[busy], free=('a',))
    f.members = lambda: ['a', 'x', 'y', 'z', 'w']
    f.sweep()
    assert calls == [('next1', 'a')]
    split = json.loads((tmp_path / 'refill/state.json').read_text())['split']
    assert split['now_dry'] == 1 and split['occupied_before']['now'] == 1


def test_unused_now_share_works_next_and_counts_idle(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('n1', lane='next'), row('u1')], free=('a', 'b'))
    f.sweep()
    assert calls == [('n1', 'a'), ('u1', 'b')]  # laned Next before unlaned
    assert json.loads((tmp_path / 'refill/state.json').read_text())['split']['now_idle'] == 1


def test_later_share_serves_oldest_first_before_next(tmp_path, monkeypatch):
    rows = [row('next1', priority=0, lane='next'),
            row('late-new', priority=4, lane='later', created_at='2026-11-01T00:00:00Z'),
            row('late-old', priority=4, lane='later', created_at='2026-01-01T00:00:00Z')]
    f, calls = feeder(tmp_path, monkeypatch, rows, free=('a', 'b', 'c'))
    f.sweep()
    # 3 members -> 1/1/1: Later oldest first, then Next, then the remaining Later.
    assert calls == [('late-old', 'a'), ('next1', 'b'), ('late-new', 'c')]


def test_refused_preview_in_the_chosen_lane_falls_through_in_the_same_tick(tmp_path, monkeypatch):
    rows = [row('now1', lane='now'), row('next1', lane='next')]
    f, calls = feeder(tmp_path, monkeypatch, rows, free=('a',),
                      preview=lambda item, worker: item != 'now1')
    assert f.sweep() == ['a'] and calls == [('next1', 'a')]


def test_occupancy_counts_one_in_hand_item_per_live_member():
    active = [row('a1', status='in_progress', assignee='crew/a', lane='now'),
              row('a2', status='in_progress', assignee='a', lane='later'),
              row('b1', status='in_progress', assignee='b'),
              row('gone', status='in_progress', assignee='down', lane='now'),
              row('c1', status='open', assignee='c', lane='now')]
    assert occupancy(active, {'a', 'b', 'c'}) == dict(now=1, next=1, later=0)


def test_failed_split_census_falls_back_and_still_feeds(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('n1', lane='next')], free=('a',))
    f.members = lambda: (_ for _ in ()).throw(TimeoutError())
    assert f.sweep() == ['a'] and calls == [('n1', 'a')]
    split = json.loads((tmp_path / 'refill/state.json').read_text())['split']
    assert split['census'] == 'unknown:TimeoutError' and split['members'] == 1


def test_stale_pending_for_a_down_worker_is_not_occupancy():
    # 6vto.6 live tick 04:13Z: two retained indeterminate sends to DOWN workers
    # (franklin, kelly) inflated next occupancy to 7 with 5 live members.
    active = [row('a1', status='in_progress', assignee='a', lane='next')]
    pending = {'down': {'item': 'x', 'at': 1, 'lane': None},
               'a': {'item': 'a1', 'at': 1, 'lane': 'next'},
               'b': {'item': 'y', 'at': 1, 'lane': 'now'}}
    # down: not live -> ignored; a: already in hand -> not twice; b: live, counted.
    assert occupancy(active, {'a', 'b', 'c'}, pending) == dict(now=1, next=1, later=0)


def test_split_occupancy_never_exceeds_live_members(tmp_path, monkeypatch):
    busy = row('b1', status='in_progress', assignee='b', lane='next')
    f, calls = feeder(tmp_path, monkeypatch, [row('n1', lane='next')], active=[busy], free=('a',))
    state = tmp_path / 'refill'
    state.mkdir()
    (state / 'state.json').write_text(json.dumps({'pending': {
        'franklin': {'item': 'aegis-1tb', 'at': 1}, 'kelly': {'item': 'aegis-c9n', 'at': 1}}}))
    f.members = lambda: ['a', 'b']
    f.sweep()
    split = json.loads((state / 'state.json').read_text())['split']
    assert split['occupied_before'] == dict(now=0, next=1, later=0) and split['members'] == 2
    assert calls == [('n1', 'a')]


# aegis-nwh: refill consumes the stored seeds_work_rank_v2 order inside a lane.
from datetime import datetime, timezone
from shantytown import backlog_rank_report as rank_report
from shantytown.refill import ranked
from shantytown.sd import StoreProof

RANK_NOW = datetime(2026, 11, 8, 11, tzinfo=timezone.utc)
RANK_PROOF = StoreProof('--quipu', None, 'https://example.test', 'test', 'urn:test:board')


def rank_sweep(tmp_path, monkeypatch, candidates, reader, *, when=RANK_NOW):
    monkeypatch.setattr(rank_report, 'deployment_default', lambda root, key: '1')
    monkeypatch.setattr(rank_report, 'resolve_server', lambda **kw: RANK_PROOF.quipu_url)
    logs = []
    rank_report.sweep(tmp_path, candidates, lambda: RANK_PROOF, now=when,
                      log=logs.append, reader=reader)
    return logs


def query_order(ids):
    """A rank_v2 reader that returns the window in the given (graph) order."""
    def reader(root, name, params, **bounds):
        assert name == 'seeds_work_rank_v2'
        chosen = [params[k] for k in sorted(params) if k.startswith('id')]
        assert sorted(chosen) == sorted(ids)
        return [dict(id=i, revision=1, priority=1, status='open', assignee=None,
                     created_at='2026-11-01T00:00:00Z', due_at=None,
                     sampled_at=params['now'], deferral_observation='UNKNOWN') for i in ids]
    return reader


def rank_rows():
    base = dict(created_at='2026-11-01T00:00:00Z')
    return [row('a', lane='next', **base), row('b', lane='next', **base),
            row('c', lane='next', **base), row('u', **base)]


def refill_calls(tmp_path, monkeypatch, rows, free, when=RANK_NOW):
    monkeypatch.setattr(rank_report, 'datetime',
                        type('Clock', (datetime,), {'now': classmethod(lambda cls, tz=None: when)}))
    f, calls = feeder(tmp_path, monkeypatch, rows, free=free)
    logs = []
    f.log = logs.append
    f.sweep()
    return calls, logs, json.loads((tmp_path / 'refill/state.json').read_text())['split']


def test_refill_pick_follows_rank_v2_within_next_lane(tmp_path, monkeypatch):
    rows = rank_rows()
    logs = rank_sweep(tmp_path, monkeypatch, rows, query_order(['c', 'a', 'b', 'u']))
    assert 'consumed as refill in-lane order' in logs[0] and 'advisory only' not in logs[0]
    calls, refill_logs, split = refill_calls(tmp_path, monkeypatch, rows, ('w1', 'w2', 'w3'))
    # Today's order would be a, b, c; the graph order is c, a, b. Laned Next
    # still precedes unlaned: the lane model is unchanged.
    assert [item for item, _ in calls] == ['c', 'a', 'b']
    assert split['rank'].startswith('graph rank seeds_work_rank_v2 4 ranked')
    assert any('consumed head c, a, b, u' in line for line in refill_logs)


def test_unranked_tail_keeps_todays_order_after_the_window():
    rows = ordered([row('p0', priority=0), row('t2', priority=2), row('t1', priority=1),
                    row('r1', priority=1), row('r0', priority=1)])
    assert [r['id'] for r in rows] == ['p0', 'r0', 'r1', 't1', 't2']
    # Window ranked r1 before p0; everything outside keeps today's order after.
    assert [r['id'] for r in ranked(rows, ['r1', 'p0'])] == ['r1', 'p0', 'r0', 't1', 't2']
    assert [r['id'] for r in ranked(rows, None)] == [r['id'] for r in rows]


def test_later_lane_stays_oldest_first_rank_only_breaks_ties():
    old = dict(created_at='2026-01-01T00:00:00Z')
    new = dict(created_at='2026-11-01T00:00:00Z')
    rows = ranked([row('l-new', lane='later', **new), row('l-old', lane='later', **old),
                   row('l-old2', lane='later', **old)], ['l-new', 'l-old2', 'l-old'])
    seq = lane_sequence(rows, quotas(3), dict(now=0, next=0, later=0))
    assert [r['id'] for _, r in seq] == ['l-old', 'l-old2', 'l-new']


@pytest.mark.parametrize('failure', ['timeout', 'coverage'])
def test_unknown_query_falls_back_to_todays_order_never_empty(tmp_path, monkeypatch, failure):
    rows = rank_rows()
    rank_sweep(tmp_path, monkeypatch, rows, query_order(['c', 'a', 'b', 'u']))
    assert (tmp_path / 'notify' / rank_report.ORDER).exists()
    def broken(*a, **kw):
        if failure == 'timeout':
            raise TimeoutError('fixture timeout')
        return []
    later = RANK_NOW.replace(minute=10)
    with pytest.raises((TimeoutError, ValueError)):
        rank_sweep(tmp_path, monkeypatch, rows, broken, when=later)
    # The failed attempt removed the previous order rather than leaving it live.
    assert not (tmp_path / 'notify' / rank_report.ORDER).exists()
    calls, logs, split = refill_calls(tmp_path, monkeypatch, rows, ('w1', 'w2', 'w3', 'w4'), later)
    assert [item for item, _ in calls] == ['a', 'b', 'c', 'u']
    assert split['rank'] == 'no current graph rank'
    assert any("today's priority order" in line for line in logs)


@pytest.mark.parametrize('record', [
    'not json', '[]', '{"at": 1}', '{"at": true, "order": ["c"]}',
    '{"at": 1e30, "order": ["c"]}', '{"at": 0, "order": ["c"]}',
    '{"at": %d, "order": ["c", "c"]}' % RANK_NOW.timestamp(),
    '{"at": %d, "order": []}' % RANK_NOW.timestamp(),
])
def test_stale_future_or_malformed_order_is_unknown_not_consumed(tmp_path, monkeypatch, record):
    path = tmp_path / 'notify' / rank_report.ORDER
    path.parent.mkdir()
    path.write_text(record)
    order, reason = rank_report.consumed_order(tmp_path, now=RANK_NOW)
    assert order is None and ('UNKNOWN' in reason or 'stale' in reason)
    calls, _, _ = refill_calls(tmp_path, monkeypatch, rank_rows(), ('w1',))
    assert calls == [('a', 'w1')]


def test_fresh_order_is_consumed_and_can_fail(tmp_path):
    # The check says yes on a fresh record and no once it ages past the bound.
    path = tmp_path / 'notify' / rank_report.ORDER
    path.parent.mkdir()
    path.write_text(json.dumps({'at': RANK_NOW.timestamp(), 'order': ['c', 'a']}))
    assert rank_report.consumed_order(tmp_path, now=RANK_NOW)[0] == ['c', 'a']
    from datetime import timedelta
    stale = RANK_NOW + timedelta(seconds=rank_report.ORDER_MAX_AGE + 1)
    assert rank_report.consumed_order(tmp_path, now=stale)[0] is None


# Reservations that cannot resolve, and one alert digest per idle owner.
def pending_state(tmp_path, pending, **kw):
    directory = tmp_path / 'refill'
    directory.mkdir(exist_ok=True)
    (directory / 'state.json').write_text(json.dumps({'pending': pending} | kw))


def read_state(tmp_path):
    return json.loads((tmp_path / 'refill/state.json').read_text())


def abandoned(tmp_path):
    lines = (tmp_path / 'refill/observations.jsonl').read_text().splitlines()
    return [r for r in map(json.loads, lines) if 'abandoned' in r]


def stop(tmp_path, name):
    from shantytown.stopped import FilesStops
    FilesStops(tmp_path / 'stopped').record(name, 500, by='operator')


class Cards:
    def __init__(self, *retired):
        self.retired = retired

    def get(self, name):
        if name == 'uncarded':
            raise LookupError(name)
        return NS(name=name, retired=name in self.retired)


@pytest.fixture
def pushed(monkeypatch):
    from shantytown import notify
    sent = []
    monkeypatch.setattr(notify, 'push_to_admin',
                        lambda reg, panes, text: sent.append(text) or True)
    return sent


@pytest.mark.parametrize('why', ['operator-stopped', 'retired'])
def test_pending_of_a_worker_down_on_purpose_is_dropped_and_journalled_once(
        tmp_path, monkeypatch, pushed, why):
    from shantytown import refill
    pending_state(tmp_path, {'gone': {'item': 'x', 'at': 900, 'lane': 'next'},
                             'live': {'item': 'y', 'at': 900},
                             'uncarded': {'item': 'z', 'at': 900}})
    f, _ = feeder(tmp_path, monkeypatch, [], free=())
    f.reg = Cards('gone') if why == 'retired' else Cards()
    if why == 'operator-stopped':
        stop(tmp_path, 'gone')
    f.sweep()
    f.sweep()
    assert set(read_state(tmp_path)['pending']) == {'live', 'uncarded'}
    assert abandoned(tmp_path) == [{'at': 1000, 'worker': 'gone', 'abandoned': {
        'item': 'x', 'at': 900, 'lane': 'next', 'reason': f'abandoned: {why}'}}]
    refill.report(tmp_path, f.reg, None)
    assert len(pushed) == 1 and 'live, uncarded' in pushed[0] and 'gone' not in pushed[0]


def test_drop_happens_even_when_the_board_cannot_be_read(tmp_path, monkeypatch):
    pending_state(tmp_path, {'gone': {'item': 'x', 'at': 900}})
    stop(tmp_path, 'gone')
    f, _ = feeder(tmp_path, monkeypatch, [])
    f.snapshot = lambda: (_ for _ in ()).throw(TimeoutError())
    f.sweep()
    assert read_state(tmp_path)['pending'] == {} and len(abandoned(tmp_path)) == 1


def test_pending_expires_at_the_ttl_and_not_before(tmp_path, monkeypatch):
    from shantytown.refill import PENDING_TTL
    pending_state(tmp_path, {'a': {'item': 'x', 'at': 1000}})
    f, calls = feeder(tmp_path, monkeypatch, [row('x')], free=('a', 'b'))
    f.clock = lambda: 1000 + PENDING_TTL - 1
    f.sweep()
    assert not calls and read_state(tmp_path)['pending'] and not abandoned(tmp_path)
    f.clock = lambda: 1000 + PENDING_TTL
    f.sweep()
    assert [r['abandoned']['reason'] for r in abandoned(tmp_path)] == ['abandoned: expired']
    assert [item for item, _ in calls] == ['x'] and read_state(tmp_path)['pending'] == {}


def test_workers_down_on_purpose_are_not_candidates(tmp_path, monkeypatch):
    f, calls = feeder(tmp_path, monkeypatch, [row('new'), row('owned', assignee='b')],
                      free=('a', 'b', 'c', 'd'))
    f.reg = Cards('c')
    stop(tmp_path, 'a')
    stop(tmp_path, 'b')
    f.sweep()
    assert calls == [('new', 'd')] and set(read_state(tmp_path)['observations']) == {'d'}


def test_stale_observation_of_a_stopped_worker_is_not_reported(tmp_path, pushed):
    from shantytown import refill
    late = {'state': 'own-queue', 'item': 'x', 'idle_seconds': 9000}
    pending_state(tmp_path, {}, coverage=True,
                  observations={'gone': late, 'gone2': {'state': 'unknown'}, 'live': late})
    stop(tmp_path, 'gone')
    stop(tmp_path, 'gone2')
    refill.report(tmp_path, None, None)
    assert len(pushed) == 1 and 'live' in pushed[0] and 'gone' not in pushed[0]


def test_idle_owner_is_reported_once_whatever_other_members_do(tmp_path, pushed):
    from shantytown import refill
    def tick(coverage=True, **idle):
        pending_state(tmp_path, {}, coverage=coverage, observations={
            name: {'state': 'own-queue', 'item': 'x', 'idle_seconds': seconds}
            for name, seconds in idle.items()})
        before = len(pushed)
        refill.report(tmp_path, None, None)
        return [text.split('own-queue:')[-1].split(']')[0] if 'own-queue:' in text else text
                for text in pushed[before:]]
    assert tick(peer=899) == []
    assert tick(peer=900) == ['peer']
    assert tick(peer=1200) == []
    assert tick(peer=1500, other=900) == ['other']
    assert tick(peer=1800) == []                     # other recovered; peer unchanged
    assert tick(peer=2100, other=900) == ['other']   # a new episode reports again
    unreachable = tick(coverage=False)
    assert len(unreachable) == 1 and 'observation-coverage' in unreachable[0]
    assert tick(peer=2400, other=1200) == []         # not observed is not recovered


def test_owner_seen_in_another_state_ends_its_idle_episode(tmp_path, pushed):
    from shantytown import refill
    idle = {'state': 'own-queue', 'item': 'x', 'idle_seconds': 900}
    for observation, total in [(idle, 1), ({'state': 'held'}, 1), (idle, 2)]:
        pending_state(tmp_path, {}, coverage=True, observations={'peer': observation})
        refill.report(tmp_path, None, None)
        assert len(pushed) == total


def test_drain_skips_routine_refill_but_allows_urgent(tmp_path, monkeypatch):
    (tmp_path / "shantytown.toml").write_text("""
[dream.sprint]
enabled = true
weekly = true
podcast_to = "editor"
drain_pct = { codex = 80 }
""")
    (tmp_path / "dream-sprint.json").write_text('{"drains":{"codex":{"since":100}}}')
    f, calls = feeder(tmp_path, monkeypatch, [row("routine"), row("urgent", priority=0)])
    from shantytown.protocols import Agent
    f.reg = NS(get=lambda name: Agent(name, harness="codex"))
    f.sweep()
    assert calls == [("urgent", "a")]
