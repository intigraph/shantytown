from dataclasses import replace
from types import SimpleNamespace
import json

import pytest

from shantytown import cli, queue_policy, work_item
from shantytown.protocols import WorkItem
from shantytown.sd import SdTracker
from shantytown.feed_audit import FeedAudit


@pytest.fixture(autouse=True)
def operator_policy(monkeypatch):
    monkeypatch.setenv('SHANTY_QUEUE_REQUESTER', 'operator')


class Native(SdTracker):
    def __init__(self):
        self.rows = []
        self.items = {}
        self.writes = []
        self.fail = None

    def queue_rows(self, lanes=('now', 'next')):
        self.lane_reads = getattr(self, 'lane_reads', []) + [tuple(lanes)]
        return [row for row in self.rows if row.get('lane') in lanes]

    def queue_owner_rows(self, owner):
        return self.rows.copy()

    def capacity_admission_rows(self, owner):
        from shantytown.answer import Answer
        return Answer.complete_read([r for r in self.rows if r.get('assignee') == owner],
                                    how='private capacity fixture')

    capacity_rows = capacity_admission_rows

    def create(self, title, **fields):
        self.writes.append(('create', title, fields))
        result = WorkItem('test-new', title=title, revision=1)
        self.items[result.id] = result
        return result

    def get(self, ident):
        return self.items[ident]

    def update(self, ident, **fields):
        self.writes.append(('update', ident, fields))
        assert fields['if_revision'] == self.items[ident].revision
        if self.fail:
            raise self.fail
        clean = {k: v for k, v in fields.items() if k not in ('if_revision', 'transition_comment')}
        self.items[ident] = replace(self.items[ident], **clean, revision=self.items[ident].revision + 1)
        self.rows = [r for r in self.rows if r['id'] != ident] + [vars(self.items[ident])]


def task(monkeypatch, tmp_path, tracker, *extra):
    monkeypatch.setenv('SHANTY_QUEUE_POLICY', 'enforce')
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    return cli.main(['--root', str(tmp_path), 'task', 'new work', *extra])


def test_intake_actual_cli_verifies_cas_and_prints_position(monkeypatch, tmp_path, capsys):
    tracker = Native()
    assert task(monkeypatch, tmp_path, tracker) == cli.OK
    assert [c[0] for c in tracker.writes] == ['create', 'update']
    fields = tracker.writes[1][2]
    assert fields['lane'] == 'next' and fields['rank'] == '1'
    assert json.loads(fields['transition_comment'])['schema'] == 'queue-intake/v1'
    assert 'Next position 1' in capsys.readouterr().out


def test_intake_partial_create_prints_id_and_does_not_recreate(monkeypatch, tmp_path, capsys):
    tracker = Native(); tracker.fail = TimeoutError('indeterminate CAS')
    assert task(monkeypatch, tmp_path, tracker) == cli.CANNOT_TELL
    assert [c[0] for c in tracker.writes] == ['create', 'update']
    text = capsys.readouterr().err
    assert 'test-new CREATED' in text and 'do not repeat create' in text


def test_intake_dry_run_has_no_write(monkeypatch, tmp_path):
    tracker = Native()
    assert task(monkeypatch, tmp_path, tracker, '--dry-run') == cli.OK
    assert tracker.writes == []


def test_explicit_off_mode_has_no_queue_reads_or_transition(monkeypatch, tmp_path):
    tracker = Native()
    def forbidden():
        raise AssertionError('off mode must not read queue policy')
    tracker.queue_rows = forbidden
    monkeypatch.setenv('SHANTY_QUEUE_POLICY', 'off')
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    assert cli.main(['--root', str(tmp_path), 'task', 'ordinary work']) == cli.OK
    assert [call[0] for call in tracker.writes] == ['create']
    assert tracker.items['test-new'].lane is None


def test_gate_counts_refused_attempt_and_does_not_weaken_existing_governor(tmp_path):
    tracker = Native(); audit = FeedAudit(tmp_path)
    target = WorkItem('test-new', lane='next', rank='1')
    gate = queue_policy.gate(tracker, audit=audit)
    assert 'not in Now' in gate(target, 'ellie')
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]['state'] == 'queue_order_refused'
    assert queue_policy.gate(tracker, lambda *a: 'gaming hold', audit=audit)(target, 'ellie') == 'gaming hold'
    assert len(audit.path.read_text().splitlines()) == 1
    queue_policy.gate(tracker, audit=audit, dry_run=True)(target, 'ellie')
    assert len(audit.path.read_text().splitlines()) == 1


def test_queue_read_failure_refuses_instead_of_using_empty_plate():
    class Partial:
        def queue_owner_rows(self, owner):
            raise RuntimeError('incomplete')
    assert 'UNKNOWN' in queue_policy.gate(Partial())(WorkItem('test-1', lane='now', rank='1'), 'ellie')


def promotion_args(tmp_path, **fields):
    return SimpleNamespace(item='test-1', item_action='update', dry_run=False,
        lane='now', rank='1', quote='Please do it now.', requester='operator',
        urgent=True, root=tmp_path, **fields)


def test_now_promotion_atomic_quote_and_cap_refusal_preserved(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    result = work_item.command(promotion_args(tmp_path), tracker)
    assert result['result'] == 'verified'
    fields = tracker.writes[0][2]
    assert fields['if_revision'] == 3 and fields['lane'] == 'now'
    assert json.loads(fields['transition_comment'])['quote'] == 'Please do it now.'


def _over_cap(*_, **__):
    raise ValueError('live lane cap or candidate budget exceeded')


@pytest.mark.parametrize('lane', ['later', 'next'])
def test_leaving_over_cap_now_with_a_rank_needs_no_queue_read(tmp_path, lane):
    """aegis-4uog: Now at 10 (cap 5) refuses the queue read; demotion must still land."""
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank=None, revision=10)
    tracker.queue_rows = _over_cap
    args = SimpleNamespace(item='test-1', item_action='update', dry_run=False,
                           lane=lane, rank='-49', root=tmp_path)
    assert work_item.command(args, tracker)['result'] == 'verified'
    fields = tracker.writes[0][2]
    assert fields['if_revision'] == 10 and fields['lane'] == lane and fields['rank'] == '-49'


def test_reorder_within_over_cap_now_still_refuses(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank='2', revision=3)
    tracker.queue_rows = _over_cap
    args = SimpleNamespace(item='test-1', item_action='update', dry_run=False,
                           rank='1', root=tmp_path)
    with pytest.raises(ValueError, match='cap or candidate budget'):
        work_item.command(args, tracker)
    assert not tracker.writes


def test_promotion_into_over_cap_now_still_refuses(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    tracker.queue_rows = _over_cap
    with pytest.raises(ValueError, match='cap or candidate budget'):
        work_item.command(promotion_args(tmp_path), tracker)
    assert not tracker.writes


def test_unquoted_promotion_has_no_write(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    args = promotion_args(tmp_path); args.quote = ''
    with pytest.raises(ValueError, match='--quote'):
        work_item.command(args, tracker)
    assert not tracker.writes


def test_other_requester_cannot_force_now_even_with_urgent_flag(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    args = promotion_args(tmp_path); args.requester = 'other'
    with pytest.raises(ValueError, match='configured requester'):
        work_item.command(args, tracker)
    assert not tracker.writes


def test_old_receipt_scope_digest_is_unchanged_by_additive_lane_field():
    from dataclasses import asdict
    from shantytown.dispatch_binding import task_digest, digest
    item = WorkItem('test-1', title='original task', rank='1', lane='now')
    original = {k: v for k, v in asdict(item).items() if k not in {
        'revision', 'status', 'assignee', 'defer_until', 'updated_at', 'lane', 'tx', 'assignee_missing'}}
    assert task_digest(item) == digest(original)
    assert task_digest(replace(item, tx=42)) == digest(original)
    assert task_digest(replace(item, rank='2')) != task_digest(item)


def test_observation_missing_malformed_and_retained_scope(tmp_path):
    assert queue_policy.observations(tmp_path)['out_of_order_attempts'] is None
    audit = FeedAudit(tmp_path)
    audit.record('one', leg='queue', worker='ellie', item='test-1', refused=True,
                 state='queue_order_refused', reason='not Now')
    observed = queue_policy.observations(tmp_path)
    assert observed['status'] == 'OBSERVED' and observed['out_of_order_attempts'] == 1
    audit.path.write_text('{malformed\n')
    assert queue_policy.observations(tmp_path)['status'] == 'UNKNOWN'


def test_unknown_ordering_is_not_counted_as_proven_out_of_order(tmp_path):
    audit = FeedAudit(tmp_path)
    queue_policy.gate(Native(), audit=audit)(WorkItem('test-unknown'), 'ellie')
    report = queue_policy.observations(tmp_path)
    assert report['status'] == 'PARTIAL'
    assert report['out_of_order_attempts'] == 0 and report['unknown_attempts'] == 1


def test_audit_suffix_counts_only_complete_records_and_reports_excluded_history(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path)
    audit.record('old', leg='queue', worker='ellie', item='old', refused=True,
                 state='queue_order_refused', reason='old refusal')
    old = audit.path.read_bytes()
    audit.record('recent', leg='queue', worker='ellie', item='recent', refused=True,
                 state='queue_order_refused', reason='recent refusal')
    recent = audit.path.read_bytes()[len(old):]
    # Start inside an earlier JSON record, including a split UTF-8 character.
    prefix = ('{"padding":"' + '\N{SNOWMAN}' * 300 + '"}\n').encode()
    audit.path.write_bytes(old + prefix + recent)
    monkeypatch.setattr(queue_policy, 'AUDIT_READ_BYTES', len(recent) + 5)
    result = queue_policy.observations(tmp_path)
    assert result['status'] == 'PARTIAL'
    assert result['out_of_order_attempts'] == 1
    assert [r['item'] for r in result['observations']] == ['recent']
    coverage = result['coverage']
    assert coverage['prefix_excluded'] is True
    assert coverage['byte_start'] == len(old + prefix)
    assert coverage['byte_end'] == len(old + prefix + recent)
    assert coverage['bytes_read'] == len(recent) + 5
    assert coverage['complete_requested_interval'] is False


def test_recent_audit_window_keeps_time_owner_filters_and_unknown_orders(tmp_path, monkeypatch):
    path = tmp_path / 'logs/feed-audit.jsonl'; path.parent.mkdir()
    def event(at, worker, state='queue_order_refused'):
        return json.dumps(dict(at=at, worker=worker, state=state, leg='queue',
                               item='test-1', refused=True)).encode() + b'\n'
    prefix = b'{"padding":"' + b'x' * 1000 + b'"}\n'
    recent = event(10, 'ellie') + event(20, 'other') + event(30, 'ellie', 'queue_order_unknown')
    path.write_bytes(prefix + recent)
    monkeypatch.setattr(queue_policy, 'AUDIT_READ_BYTES', len(recent) + 5)
    result = queue_policy.observations(tmp_path, since=15, owner='ellie')
    assert result['out_of_order_attempts'] == 0 and result['unknown_attempts'] == 1
    assert result['coverage']['first_record_epoch'] == 10
    assert result['coverage']['last_record_epoch'] == 30


def test_unfinished_audit_tail_is_excluded_explicitly_and_malformed_record_is_unknown(tmp_path):
    audit = FeedAudit(tmp_path)
    audit.record('one', leg='queue', worker='ellie', item='test-1', refused=True,
                 state='queue_order_refused', reason='not Now')
    with audit.path.open('ab') as handle:
        handle.write(b'{"unfinished":')
    result = queue_policy.observations(tmp_path)
    assert result['status'] == 'PARTIAL' and result['out_of_order_attempts'] == 1
    assert result['coverage']['trailing_partial_bytes'] == len(b'{"unfinished":')
    with audit.path.open('ab') as handle:
        handle.write(b'\n')
    assert queue_policy.observations(tmp_path)['out_of_order_attempts'] is None


def test_window_without_queue_admission_is_partial_zero_not_activation_proof(tmp_path):
    path = tmp_path / 'logs/feed-audit.jsonl'; path.parent.mkdir()
    path.write_text('{"at":1,"leg":"other"}\n')
    result = queue_policy.observations(tmp_path)
    assert result['status'] == 'PARTIAL' and result['out_of_order_attempts'] == 0
    assert result['queue_admission_observed'] is False
    assert result['coverage']['complete_requested_interval'] is False


def test_audit_record_larger_than_window_cannot_be_a_false_zero(tmp_path, monkeypatch):
    path = tmp_path / 'logs/feed-audit.jsonl'; path.parent.mkdir()
    path.write_bytes(b'x' * 200)
    monkeypatch.setattr(queue_policy, 'AUDIT_READ_BYTES', 100)
    result = queue_policy.observations(tmp_path)
    assert result['status'] == 'UNKNOWN' and result['out_of_order_attempts'] is None


def test_quoted_promotion_native_refusal_never_retries(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    tracker.fail = RuntimeError('lane now full; displace test-other first')
    with pytest.raises(RuntimeError, match='displace test-other'):
        work_item.command(promotion_args(tmp_path), tracker)
    assert len(tracker.writes) == 1
    assert tracker.items['test-1'].lane == 'next'


def test_dispatch_gate_refuses_before_any_send_or_tracker_write(tmp_path):
    from shantytown.dispatch import Dispatcher, GovernorRefused
    from shantytown.files import FilesRegistry
    from shantytown.tmux import NullPanes
    crew = tmp_path / 'crew'; crew.mkdir()
    (crew / 'ellie.json').write_text(json.dumps({'role': 'worker', 'pane': '%1'}))
    tracker = Native()
    tracker.items['test-1'] = WorkItem('test-1', title='new ask', lane='next', rank='1')
    panes = NullPanes()
    dispatcher = Dispatcher(FilesRegistry(crew), tracker, panes,
                            governor=queue_policy.gate(tracker))
    with pytest.raises(GovernorRefused, match='not in Now'):
        dispatcher.go('test-1', 'ellie')
    assert not panes.sent and not tracker.writes


def test_cli_wire_installs_gate_only_when_explicitly_enabled(tmp_path, monkeypatch):
    from shantytown import dispatch_binding, actor_identity
    from shantytown.files import FilesRegistry
    from shantytown.tmux import NullPanes
    from shantytown.dispatch import GovernorRefused
    crew = tmp_path / 'crew'; crew.mkdir()
    (crew / 'ellie.json').write_text(json.dumps({'role': 'worker', 'pane': '%1'}))
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='1')
    panes = NullPanes()
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    monkeypatch.setattr(cli, '_registry', lambda a: FilesRegistry(crew))
    monkeypatch.setattr(cli, '_panes', lambda a: panes)
    monkeypatch.setattr(cli, '_dispatch_gate', lambda a: None)
    monkeypatch.setattr(cli, '_handoff_advisor', lambda a: None)
    monkeypatch.setattr(cli, '_me', lambda a: 'operator')
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: None)
    monkeypatch.setattr(dispatch_binding, 'binding_for', lambda *a: None)
    args = SimpleNamespace(root=tmp_path, dry_run=False)
    monkeypatch.setenv('SHANTY_QUEUE_POLICY', 'enforce')
    with pytest.raises(GovernorRefused, match='not in Now'):
        cli._wire(args).go('test-1', 'ellie')
    assert not panes.sent and not tracker.writes
    monkeypatch.setenv('SHANTY_QUEUE_POLICY', 'observe')
    assert cli._wire(args).governor(tracker.items['test-1'], 'ellie') == ''
    from shantytown.queue_policy import observations
    assert observations(tmp_path)['out_of_order_attempts'] == 2
    monkeypatch.setenv('SHANTY_QUEUE_POLICY', 'off')
    assert cli._wire(args).governor is None


def test_queue_authority_config_is_strict_and_beats_environment(tmp_path, monkeypatch):
    path = tmp_path / 'shantytown.toml'
    path.write_text('[env]\nSHANTY_QUEUE_REQUESTER="owner"\n')
    monkeypatch.setenv('SHANTY_QUEUE_REQUESTER', 'other')
    assert queue_policy.setting(tmp_path, 'SHANTY_QUEUE_REQUESTER') == 'owner'
    path.write_text('[env\n')
    with pytest.raises(ValueError, match='UNKNOWN'):
        queue_policy.setting(tmp_path, 'SHANTY_QUEUE_POLICY')


@pytest.mark.parametrize('rank', ['0', None])
def test_intake_inconsistent_projection_keeps_id_without_position(monkeypatch, tmp_path, capsys, rank):
    class Stale(Native):
        def queue_rows(self):
            return [dict(row, rank=rank) for row in self.rows]

    tracker = Stale()
    assert task(monkeypatch, tmp_path, tracker) == cli.CANNOT_TELL
    result = capsys.readouterr()
    assert 'test-new CREATED' in result.err and 'do not repeat create' in result.err
    assert 'Next position' not in result.out
    assert [call[0] for call in tracker.writes] == ['create', 'update']


def test_full_now_names_candidates_before_write_but_allows_rerank(tmp_path):
    tracker = Native()
    for n in range(5, 0, -1):
        item = WorkItem(f'active-{n}', status='open', lane='now', rank=str(n), revision=1)
        tracker.items[item.id] = item
        tracker.rows.append(vars(item))
    tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    args = promotion_args(tmp_path)
    with pytest.raises(ValueError, match='Now is full.*active-1, active-2, active-3, active-4, active-5'):
        work_item.command(args, tracker)
    assert not tracker.writes
    args = _reorder_args(tmp_path, '0'); args.item = 'active-5'
    assert work_item.command(args, tracker)['result'] == 'verified'
    assert tracker.writes[0][1] == 'active-5'


def _reorder_args(tmp_path, rank):
    return SimpleNamespace(item='test-1', item_action='update', dry_run=False,
                           rank=rank, root=tmp_path)


def test_rank_only_reorder_within_now_needs_no_operator_quote(tmp_path):
    """An unranked item already in Now can receive its first rank."""
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank=None, revision=7)
    tracker.rows.append(vars(tracker.items['test-1']))
    result = work_item.command(_reorder_args(tmp_path, '3.5'), tracker)
    assert result['result'] == 'verified' and 'queue_promotion' not in result
    fields = tracker.writes[0][2]
    assert fields['if_revision'] == 7 and fields['rank'] == '3.5' and 'lane' not in fields
    assert json.loads(fields['transition_comment']) == {
        'schema': 'queue-reorder/v1', 'lane': 'now', 'previous_rank': None, 'rank': '3.5'}
    assert result['queue_reorder']['rank'] == '3.5'


def test_unquoted_reorder_within_over_cap_now_still_refuses(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank='2', revision=3)
    tracker.queue_rows = _over_cap
    with pytest.raises(ValueError, match='cap or candidate budget'):
        work_item.command(_reorder_args(tmp_path, '1'), tracker)
    assert not tracker.writes


def test_unquoted_reorder_within_now_refuses_an_incomplete_read(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank='2', revision=3)
    tracker.rows = [{'id': 'test-1', 'lane': 'now'}]      # no status: lifecycle UNKNOWN
    with pytest.raises(ValueError, match='UNKNOWN'):
        work_item.command(_reorder_args(tmp_path, '1'), tracker)
    assert not tracker.writes


def test_entry_into_now_with_only_a_rank_still_needs_the_quote(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    args = _reorder_args(tmp_path, '1'); args.lane = 'now'
    with pytest.raises(ValueError, match='--quote'):
        work_item.command(args, tracker)
    assert not tracker.writes


def _next_over_cap(tracker):
    tracker.rows += [{'id': f'next-{n}', 'lane': 'next', 'status': 'open'} for n in range(41)]


def test_reorder_within_now_reads_now_alone_so_an_over_cap_next_cannot_block_it(tmp_path):
    """Ruling B live: Next at 41 > 40 refused every reorder before (aegis-336)."""
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank=None, revision=7)
    tracker.rows.append(vars(tracker.items['test-1']))
    _next_over_cap(tracker)
    result = work_item.command(_reorder_args(tmp_path, '3.5'), tracker)
    assert result['result'] == 'verified' and tracker.lane_reads == [('now',)]
    assert tracker.writes[0][2]['rank'] == '3.5'


def test_entering_now_still_reads_both_lanes_and_refuses_an_over_cap_next(tmp_path):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='next', rank='2', revision=3)
    _next_over_cap(tracker)
    args = _reorder_args(tmp_path, '1'); args.lane = 'now'
    args.quote = 'Do this now'; args.requester = 'operator'; args.urgent = True
    with pytest.raises(ValueError, match='cap'):
        work_item.command(args, tracker)
    assert tracker.lane_reads == [('now', 'next')] and not tracker.writes


@pytest.mark.parametrize('flag', [{'quote': 'Please do it now.'}, {'requester': 'operator'}, {'urgent': True}])
def test_reorder_within_now_refuses_promotion_flags_instead_of_ignoring_them(tmp_path, flag):
    tracker = Native(); tracker.items['test-1'] = WorkItem('test-1', lane='now', rank='2', revision=3)
    tracker.rows.append(vars(tracker.items['test-1']))
    args = _reorder_args(tmp_path, '1')
    for key, value in flag.items():
        setattr(args, key, value)
    with pytest.raises(ValueError, match='apply only to entering Now'):
        work_item.command(args, tracker)
    assert not tracker.writes
