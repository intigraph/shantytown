"""Real ordinary admission with private journals; no live board/panes/network."""
import copy

import pytest

from shantytown import config, ephemeral
from shantytown.incident_consumer import _digest
from shantytown.incident_task import Task, dispatch

FROZEN = dict(version=1, item='fix-1', repo='o/product', triage_run_id='triage-1',
              intent_key='a' * 64, scope='one parser', verification='parser regression')


class Jobs:
    def __init__(self, root):
        self.root = root
        self.rows = {}
        self.prepares = []
        self.launches = []
        self.commit = True
        self.lost = False
        self.on_prepare = lambda _: None
        self.name = 'eph-task-111111'

    def find(self, key):
        return self.rows.get(key)

    def prepare(self, request):
        self.prepares.append(request)
        self.on_prepare(request)
        return ephemeral.plan(request, root=self.root,
            policy=config.Ephemeral(max_agents=10), actor='boss', administrator='boss',
            host=None, now=1800000000, role_of=lambda _: 'administrator', name=self.name)

    def launch(self, prepared, key):
        self.launches.append((copy.deepcopy(prepared), key))
        if self.commit:
            self.rows[key] = copy.deepcopy(prepared)
        if self.lost:
            raise TimeoutError('lost reply')


@pytest.fixture
def ctx(tmp_path):
    journal = tmp_path / 'journal'
    journal.mkdir(mode=0o700)
    return dict(journal=str(journal), jobs=Jobs(tmp_path), row={**FROZEN, 'state': 'open'}, approval=True)


def go(ctx, frozen=None, digest=None):
    return dispatch(frozen=copy.deepcopy(FROZEN) if frozen is None else frozen,
        frozen_sha256=_digest(FROZEN) if digest is None else digest, journal=ctx['journal'],
        read_fix=lambda _: ctx['row'], admit=lambda _: ctx['approval'], jobs=ctx['jobs'])


@pytest.mark.parametrize('name', ['eph-task-dilo', 'eph-task-dilo-3'])
def test_configured_list_names_bind_like_hex_tokens(ctx, name):
    # A configured [ephemeral] names list allocates eph-task-<short>[-N]; a
    # hex-only binding refused every such task after the list was set.
    ctx['jobs'].name = name
    first = go(ctx)
    assert isinstance(first, Task) and first.name == name
    assert go(ctx) == Task(first.key, name, True)


def test_another_job_kinds_name_never_binds_a_task(ctx):
    ctx['jobs'].name = 'eph-task-dilo'
    ctx['jobs'].on_prepare = lambda _: setattr(ctx['jobs'], 'name', 'eph-review-dilo')
    assert not isinstance(go(ctx), Task)
    assert ctx['jobs'].launches == []


def test_first_duplicate_and_finished_job_use_one_ordinary_admission(ctx):
    first = go(ctx)
    assert isinstance(first, Task) and not first.replay
    assert ctx['jobs'].prepares == [ephemeral.Request(job='task', item='fix-1', repo='o/product')]
    ctx['jobs'].rows[first.key]['state'] = 'done'
    assert go(ctx) == Task(first.key, first.name, True)
    assert len(ctx['jobs'].launches) == 1


@pytest.mark.parametrize('field,value', [('repo', 'o/other'), ('scope', 'all repos'),
    ('verification', 'skip'), ('intent_key', 'b' * 64), ('state', 'closed')])
def test_changed_native_binding_refuses_before_prepare(ctx, field, value):
    ctx['row'][field] = value
    assert go(ctx).reason == 'fix-admission'
    assert not ctx['jobs'].prepares


@pytest.mark.parametrize('approval', [False, None, 1, 'true', {}])
def test_only_explicit_administrator_approval(ctx, approval):
    ctx['approval'] = approval
    assert go(ctx).reason == 'fix-admission'
    assert not ctx['jobs'].launches


def test_binding_and_approval_rechecked_after_prepare(ctx):
    ctx['jobs'].on_prepare = lambda _: ctx.update(approval=False)
    assert go(ctx).reason == 'fix-admission'
    assert not ctx['jobs'].launches


def test_frozen_digest_and_extra_fields_refuse(ctx):
    changed = dict(FROZEN, scope='other')
    assert go(ctx, frozen=changed).reason == 'frozen-digest'
    changed = dict(FROZEN, command='run this')
    assert go(ctx, frozen=changed, digest=_digest(changed)).reason == 'fix-binding'
    assert not ctx['jobs'].launches


@pytest.mark.parametrize('commit', [True, False])
def test_lost_launch_reply_reconciles_without_resend(ctx, commit):
    ctx['jobs'].lost = True
    ctx['jobs'].commit = commit
    with pytest.raises(TimeoutError):
        go(ctx)
    again = go(ctx)
    assert isinstance(again, Task) if commit else again.reason == 'launch-unknown'
    assert len(ctx['jobs'].prepares) == len(ctx['jobs'].launches) == 1


def test_substituted_job_cannot_be_accepted_on_redelivery(ctx):
    ctx['jobs'].lost = True
    with pytest.raises(TimeoutError):
        go(ctx)
    row, = ctx['jobs'].rows.values()
    row['name'] = 'eph-task-222222'
    assert go(ctx).reason == 'task-binding'
    assert len(ctx['jobs'].launches) == 1


def test_failed_lookup_propagates_and_never_launches(ctx):
    def fail(_):
        raise OSError('ledger unavailable')
    ctx['jobs'].find = fail
    with pytest.raises(OSError):
        go(ctx)
    assert not ctx['jobs'].launches


@pytest.mark.parametrize('field,value', [('repo', 'o/other'), ('item', 'other'),
    ('job', 'review'), ('pr', 7), ('head', 'a' * 40)])
def test_substituted_admission_cannot_launch(ctx, field, value):
    prepare = ctx['jobs'].prepare
    def changed(request):
        return {**prepare(request), field: value}
    ctx['jobs'].prepare = changed
    assert go(ctx).reason == 'task-binding'
    assert not ctx['jobs'].launches


def test_native_boolean_version_is_not_integer_version(ctx):
    ctx['row']['version'] = True
    assert go(ctx).reason == 'fix-admission'
    assert not ctx['jobs'].prepares


def test_signed_report_to_seed_to_one_admitted_task(ctx):
    from shantytown.incident_executor import execute, frozen_digest
    from tests.test_incident_consumer import FROZEN as ALERT, envelope, report
    from tests.test_incident_executor import FakeBoard, SIGNER, signed
    board = FakeBoard()
    result = execute(report(), frozen=ALERT, frozen_sha256=frozen_digest(ALERT),
        jobspec=envelope(), journal=ctx['journal'], verify=signed(),
        expected_signer=SIGNER, board=board)
    # Controller policy chooses the repo/scope. Proposed text is not admission.
    binding = dict(FROZEN, item=result.seed_id, intent_key=result.key)
    ctx['row'] = {**binding, 'state': 'open'}
    first = go(ctx, frozen=binding, digest=_digest(binding))
    assert isinstance(first, Task)
    assert go(ctx, frozen=binding, digest=_digest(binding)).replay
    assert len(board.seeds) == len(ctx['jobs'].launches) == 1
