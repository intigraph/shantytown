"""Offline H3 controls: normal ephemeral planner, no panes or production launch."""
import copy
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from shantytown import config, ephemeral
from shantytown.incident_consumer import _digest
from shantytown.incident_review import Review, dispatch

HEAD = 'a' * 40
MOVED = 'b' * 40
AUTHOR = 'eph-task-123abc'
FROZEN = dict(version=1, item='fix-1', repo='o/product', pr=12,
              author_agent=AUTHOR, task_run_id='task-run-1')


class Jobs:
    def __init__(self, root):
        self.root = root
        self.records = {}
        self.prepares = []
        self.launches = []
        self.name = 'eph-review-111111'
        self.lost = False
        self.commit = True

    def find(self, key):
        return self.records.get(key)

    def prepare(self, request):
        self.prepares.append(request)
        # Existing authority, cap and supervision path; not a parallel launcher.
        return ephemeral.plan(request, root=self.root,
            policy=config.Ephemeral(max_agents=10), actor='boss', administrator='boss',
            host=None, now=1800000000, role_of=lambda _: 'administrator', name=self.name)

    def launch(self, prepared, key):
        self.launches.append((copy.deepcopy(prepared), key))
        if self.commit:
            self.records[key] = copy.deepcopy(prepared)
        if self.lost:
            raise TimeoutError('lost launch reply')


@pytest.fixture
def ctx(tmp_path):
    journal = tmp_path / 'journal'
    journal.mkdir(mode=0o700)
    return dict(journal=str(journal), jobs=Jobs(tmp_path),
                row=dict(repo='o/product', pr=12, head=HEAD, state='open', author_agent=AUTHOR))


def go(ctx, *, head=HEAD, action='opened', frozen=None, digest=None, mode=None, reader=None):
    return dispatch(dict(action=action, repo='o/product', pr=12, head=head),
        frozen=copy.deepcopy(FROZEN) if frozen is None else frozen,
        frozen_sha256=_digest(FROZEN) if digest is None else digest,
        journal=ctx['journal'], read_pr=reader or (lambda *_: ctx['row']),
        review_mode=lambda _: mode, jobs=ctx['jobs'])


@pytest.mark.parametrize('name', ['eph-review-raptor', 'eph-review-raptor-2'])
def test_configured_list_names_bind_like_hex_tokens(ctx, name):
    ctx['jobs'].name = name
    first = go(ctx)
    assert getattr(first, 'name', None) == name
    assert len(ctx['jobs'].launches) == 1


def test_open_duplicate_completed_job_and_head_move(ctx):
    first = go(ctx)
    assert isinstance(first, Review) and not first.replay and first.head == HEAD
    assert ctx['jobs'].prepares[0] == ephemeral.Request(
        job='review', item='fix-1', repo='o/product', pr=12, head=HEAD)
    assert ctx['jobs'].launches[0][0]['administrator'] == 'boss'
    assert ctx['jobs'].launches[0][0]['max_turns'] > 0
    # A finished job still owns this head, including a different delivery action.
    ctx['jobs'].records[first.key]['state'] = 'done'
    assert go(ctx, action='synchronize') == Review(first.key, first.name, HEAD, True)
    assert len(ctx['jobs'].launches) == 1
    ctx['row']['head'] = MOVED
    ctx['jobs'].name = 'eph-review-222222'
    moved = go(ctx, head=MOVED, action='synchronize')
    assert moved.key != first.key and moved.name != first.name and moved.head == MOVED
    assert len(ctx['jobs'].launches) == 2
    assert go(ctx).reason == 'pr-binding'  # stale delivery cannot reselect old head


@pytest.mark.parametrize('fault', ['head', 'repo', 'pr', 'author_agent', 'state'])
def test_current_pr_must_match_native_task_binding(ctx, fault):
    ctx['row'][fault] = {'head':MOVED, 'repo':'o/other', 'pr':13,
                         'author_agent':'someone-else', 'state':'closed'}[fault]
    assert go(ctx).reason == 'pr-binding'
    assert ctx['jobs'].prepares == ctx['jobs'].launches == []


def test_changed_frozen_input_cannot_authorize_a_review(ctx):
    frozen = dict(FROZEN, item='other')
    assert go(ctx, frozen=frozen).reason == 'frozen-digest'
    assert not ctx['jobs'].launches


@pytest.mark.parametrize('mode,reason', [('none','review-not-required'), ('bogus','review-policy')])
def test_configured_no_review_and_invalid_policy_spawn_nothing(ctx, mode, reason):
    assert go(ctx, mode=mode).reason == reason
    assert not ctx['jobs'].prepares and not ctx['jobs'].launches


@pytest.mark.parametrize('mode', [None, 'non-author'])
def test_unknown_repo_defaults_to_non_author(ctx, mode):
    assert isinstance(go(ctx, mode=mode), Review)


@pytest.mark.parametrize('fault', ['author', 'head', 'item', 'job'])
def test_wrong_prepared_reviewer_or_binding_never_launches(ctx, fault):
    original = ctx['jobs'].prepare
    def prepare(req):
        rec = original(req)
        rec[{'author':'name','head':'head','item':'item','job':'job'}[fault]] = {
            'author':AUTHOR.upper(), 'head':MOVED, 'item':'other', 'job':'task'}[fault]
        return rec
    ctx['jobs'].prepare = prepare
    assert go(ctx).reason == 'reviewer-binding'
    assert not ctx['jobs'].launches


def test_head_move_during_admission_aborts_before_claim_or_launch(ctx):
    calls = []
    def reader(*_):
        calls.append(1)
        return dict(ctx['row'], head=HEAD if len(calls) == 1 else MOVED)
    assert go(ctx, reader=reader).reason == 'pr-binding'
    assert not ctx['jobs'].launches


@pytest.mark.parametrize('committed', [False, True])
def test_lost_reply_only_reconciles_never_resends(ctx, committed):
    ctx['jobs'].lost, ctx['jobs'].commit = True, committed
    with pytest.raises(TimeoutError):
        go(ctx)
    before = list(ctx['jobs'].launches)
    result = go(ctx)
    if committed:
        assert isinstance(result, Review) and result.replay
    else:
        assert result.reason == 'launch-unknown'
    assert ctx['jobs'].launches == before and len(ctx['jobs'].prepares) == 1


def test_parallel_deliveries_reserve_only_one_launch(ctx):
    barrier = threading.Barrier(2)
    original = ctx['jobs'].prepare
    def prepare(req):
        value = original(req)
        barrier.wait(timeout=5)
        return value
    ctx['jobs'].prepare = prepare
    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(lambda _: go(ctx), range(2)))
    assert len(ctx['jobs'].launches) == 1
    assert sum(isinstance(r, Review) for r in results) == 1
    assert next(r for r in results if not isinstance(r, Review)).reason == 'launch-unknown'


def test_claim_write_failure_precedes_launch(ctx, monkeypatch):
    import shantytown.incident_review as module
    def fail(*_): raise OSError('disk full')
    monkeypatch.setattr(module, '_create_once', fail)
    with pytest.raises(OSError): go(ctx)
    assert not ctx['jobs'].launches


def test_failed_receipt_write_recovers_by_job_key(ctx, monkeypatch):
    import shantytown.incident_review as module
    original = module._create_once
    def write(directory, name, body):
        if name.startswith('review-') and not name.startswith('review-claim-'):
            raise OSError('disk full')
        return original(directory, name, body)
    monkeypatch.setattr(module, '_create_once', write)
    with pytest.raises(OSError): go(ctx)
    monkeypatch.setattr(module, '_create_once', original)
    assert go(ctx).replay
    assert len(ctx['jobs'].launches) == 1


def test_completed_receipt_does_not_depend_on_live_pool_record(ctx):
    first = go(ctx)
    ctx['jobs'].records.clear()
    assert go(ctx).name == first.name
    assert len(ctx['jobs'].launches) == 1


def test_admission_refusal_never_claims_or_calls_launcher(ctx):
    original = ctx['jobs'].prepare
    def refuse(_): raise ephemeral.Refused('pool is held')
    ctx['jobs'].prepare = refuse
    with pytest.raises(ephemeral.Refused, match='pool is held'):
        go(ctx)
    assert not ctx['jobs'].launches
    ctx['jobs'].prepare = original
    assert isinstance(go(ctx), Review)


def test_unreadable_forge_is_unknown_not_permission_to_spawn(ctx):
    def unavailable(*_): raise TimeoutError('forge unavailable')
    with pytest.raises(TimeoutError): go(ctx, reader=unavailable)
    assert not ctx['jobs'].prepares


def test_foreign_lookup_receipt_refuses_without_a_second_launch(ctx):
    first = go(ctx)
    from pathlib import Path
    Path(ctx['journal'], 'review-' + first.key + '.json').unlink()
    ctx['jobs'].records[first.key]['head'] = MOVED
    assert go(ctx).reason == 'review-binding'
    assert len(ctx['jobs'].launches) == 1


def test_valid_review_principal_cannot_review_its_own_authored_pr(ctx):
    frozen = dict(FROZEN, author_agent='EPH-REVIEW-111111')
    ctx['row']['author_agent'] = frozen['author_agent']
    assert go(ctx, frozen=frozen, digest=_digest(frozen)).reason == 'reviewer-binding'
    assert not ctx['jobs'].launches


@pytest.mark.parametrize('lost_reply', [False, True])
def test_launcher_cannot_mutate_selected_identity_and_receipt_together(ctx, lost_reply):
    original = ctx['jobs'].launch
    def launch(prepared, key):
        prepared['name'] = 'eph-review-333333'
        original(prepared, key)
    ctx['jobs'].launch = launch
    ctx['jobs'].lost = lost_reply
    if lost_reply:
        with pytest.raises(TimeoutError):
            go(ctx)
    else:
        assert go(ctx).reason == 'review-binding'
    assert go(ctx).reason == 'review-binding'
    assert len(ctx['jobs'].launches) == len(ctx['jobs'].prepares) == 1


def test_whitespace_author_alias_refuses_frozen_binding(ctx):
    frozen = dict(FROZEN, author_agent=' eph-review-111111 ')
    ctx['row']['author_agent'] = frozen['author_agent']
    assert go(ctx, frozen=frozen, digest=_digest(frozen)).reason == 'task-binding'
    assert not ctx['jobs'].prepares


@pytest.mark.parametrize('fault', ['missing', 'version', 'key', 'head', 'name', 'extra'])
def test_reconciliation_requires_valid_durable_admission_claim(ctx, fault):
    import json
    from pathlib import Path
    ctx['jobs'].lost = True
    with pytest.raises(TimeoutError):
        go(ctx)
    key = ctx['jobs'].launches[0][1]
    claim = Path(ctx['journal'], 'review-claim-' + key + '.json')
    if fault == 'missing':
        claim.unlink()
    else:
        admitted = json.loads(claim.read_text())
        admitted[fault] = {'version': True, 'key': 'other', 'head': MOVED,
                           'name': 'eph-review-333333', 'extra': 'unexpected'}[fault]
        claim.write_text(json.dumps(admitted))
    assert go(ctx).reason == 'review-binding'
    assert len(ctx['jobs'].launches) == len(ctx['jobs'].prepares) == 1
    assert not Path(ctx['journal'], 'review-' + key + '.json').exists()
