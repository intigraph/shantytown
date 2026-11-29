import copy
import json

import pytest

from shantytown.incident_consumer import _digest
from shantytown.incident_executor import Executed
from shantytown.incident_fix_binding import freeze
from shantytown.incident_report import Refusal
from tests.test_incident_executor import FakeBoard, go as execute
from tests.test_incident_task import Jobs
from shantytown.incident_task import Task, dispatch

POLICY = dict(repo='o/product', scope='one parser', verification='parser regression')


@pytest.fixture
def ctx(tmp_path):
    journal = tmp_path / 'journal'
    journal.mkdir(mode=0o700)
    board = FakeBoard()
    result = execute(str(journal), board)
    return journal, board, result


def test_signed_execution_freezes_controller_scope_and_admits_one_task(ctx, tmp_path):
    journal, board, result = ctx
    policy = copy.deepcopy(POLICY)
    binding = freeze(result, policy=policy, journal=str(journal))
    policy['scope'] = 'mutated after freezing'
    assert binding == dict(version=1, item=result.seed_id, triage_run_id=result.run_id,
                           intent_key=result.key, **POLICY)
    assert freeze(result, policy=POLICY, journal=str(journal)) == binding
    jobs = Jobs(tmp_path)
    row = {**binding, 'state': 'open'}  # native board adapter is still a separate gate
    args = dict(frozen=binding, frozen_sha256=_digest(binding), journal=str(journal),
                read_fix=lambda _: row, admit=lambda _: True, jobs=jobs)
    first = dispatch(**args)
    assert isinstance(first, Task) and dispatch(**args).replay
    assert len(board.seeds) == len(jobs.launches) == 1


@pytest.mark.parametrize('field', ['repo', 'scope', 'verification'])
def test_changed_controller_policy_cannot_rebind_an_execution(ctx, field):
    journal, _, result = ctx
    first = freeze(result, policy=POLICY, journal=str(journal))
    changed = {**POLICY, field: 'o/other' if field == 'repo' else 'other'}
    assert freeze(result, policy=changed, journal=str(journal)) == Refusal('fix-binding-conflict')
    assert freeze(result, policy=POLICY, journal=str(journal)) == first


@pytest.mark.parametrize('field', ['seed_id', 'run_id', 'key'])
def test_substituted_execution_receipt_is_refused(ctx, field):
    journal, _, result = ctx
    args = dict(run_id=result.run_id, seed_id=result.seed_id, key=result.key, replay=False)
    args[field] = 'b' * 64 if field == 'key' else 'other'
    assert freeze(Executed(**args), policy=POLICY, journal=str(journal)) == Refusal('execution-binding')
    assert not list(journal.glob('fix-binding-*'))


def test_missing_receipt_does_not_trust_an_executed_instance(ctx):
    journal, _, result = ctx
    (journal / ('executed-' + result.key + '.json')).unlink()
    assert freeze(result, policy=POLICY, journal=str(journal)) == Refusal('execution-binding')


@pytest.mark.parametrize('policy', [None, [], {}, {**POLICY, 'command': 'run'},
    {**POLICY, 'scope': ''}, {**POLICY, 'verification': True}])
def test_malformed_policy_refuses_before_persisting(ctx, policy):
    journal, _, result = ctx
    assert freeze(result, policy=policy, journal=str(journal)) == Refusal('fix-policy')
    assert not list(journal.glob('fix-binding-*'))


def test_boolean_receipt_version_is_not_integer_version(ctx):
    journal, _, result = ctx
    path = journal / ('executed-' + result.key + '.json')
    receipt = json.loads(path.read_text())
    receipt['version'] = True
    path.write_text(json.dumps(receipt))
    assert freeze(result, policy=POLICY, journal=str(journal)) == Refusal('execution-binding')


def test_oversized_binding_is_not_written(ctx):
    journal, _, result = ctx
    assert freeze(result, policy={**POLICY, 'scope': 'x' * 4096}, journal=str(journal)) == Refusal('fix-binding-size')


def test_unsafe_binding_file_propagates_without_replacing_it(ctx, tmp_path):
    journal, _, result = ctx
    outside = tmp_path / 'outside'
    outside.write_text('preserve')
    path = journal / ('fix-binding-' + result.key + '.json')
    path.symlink_to(outside)
    with pytest.raises(OSError):
        freeze(result, policy=POLICY, journal=str(journal))
    assert outside.read_text() == 'preserve'


def test_frozen_binding_does_not_grant_approval(ctx, tmp_path):
    journal, _, result = ctx
    binding = freeze(result, policy=POLICY, journal=str(journal))
    jobs = Jobs(tmp_path)
    got = dispatch(frozen=binding, frozen_sha256=_digest(binding), journal=str(journal),
                   read_fix=lambda _: {**binding, 'state': 'open'},
                   admit=lambda _: False, jobs=jobs)
    assert got == Refusal('fix-admission') and not jobs.launches


def test_mutating_returned_binding_cannot_change_durable_scope(ctx):
    journal, _, result = ctx
    binding = freeze(result, policy=POLICY, journal=str(journal))
    binding['scope'] = 'all repositories'
    assert freeze(result, policy=POLICY, journal=str(journal))['scope'] == POLICY['scope']
