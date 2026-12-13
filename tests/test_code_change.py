"""One signed st-code-change-v1 run per PR, advanced by the jobs that witness it.

Each claim is shown able to say no: every edge signs, every illegal step is
refused before a signer is asked, a second job joins instead of starting a
rival run, and the real shuttle signatures verify while a tampered one fails.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from shantytown import code_change as cc
from shantytown import ephemeral as eph
from shantytown import job_run_compat, job_runs

DEFN = job_run_compat.CODE_CHANGE
HEAD = 'a' * 40
GREEN = [{'app': {'id': 1}, 'name': 'test', 'status': 'completed', 'conclusion': 'success',
          'started_at': '2026-12-12T00:00:00Z', 'id': 1}]


@pytest.fixture(autouse=True)
def local_definitions(monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'local')
    monkeypatch.setenv('SHANTY_JOB_RUNS', 'none')     # nothing reaches a real signer


class Shuttle:
    """An in-memory shuttle: it folds runs on the definition's edges and refuses
    what shuttle refuses, so a test sees which calls reached the signer."""

    def __init__(self, identity='sattler'):
        self.identity = identity
        self.runs, self.calls = {}, []

    def start(self, defn, run):
        self.calls.append(('start', run))
        if run in self.runs:
            raise job_runs.RunRefused(f"run '{run}' already exists")
        self.runs[run] = defn['initial']

    def advance(self, run, step):
        self.calls.append(('advance', run, step))
        self.runs[run] = job_runs.next_state(DEFN, self.runs[run], step)

    def status(self, run):
        if run not in self.runs:
            raise job_runs.RunRefused(f"unknown run '{run}'")
        return self.runs[run]

    def verify(self, run):
        return 'ok'

    def advances(self):
        return [c[2] for c in self.calls if c[0] == 'advance']


def job(root, name, kind='task', pr=12):
    rec = {'name': name, 'job': kind, 'repo': 'intigraph/shantytown', 'pr': pr,
           'head': HEAD, 'administrator': 'sattler', 'state': eph.LIVE,
           'shuttle_run': {'run': name, 'state': 'claimed', 'steps': ['claim']}}
    eph.write(root, rec, _run_update=True)
    return rec


RUN = 'code-change-intigraph--shantytown-pr12'


def at(root, signer, state):
    """Walk a fresh PR run to `state` along the definition's own edges."""
    rec = job(root, 'eph-task-seed01')
    path = job_runs._path_between(DEFN, DEFN['initial'], state)
    assert path is not None
    if path:
        cc.advance(root, rec, path, signer=signer)
    else:
        cc.advance(root, rec, [], signer=signer)
    assert cc.read(root, RUN)['state'] == state
    return rec


# --- the run name -------------------------------------------------------------

def test_run_name_is_deterministic_and_unambiguous():
    assert cc.run_id('intigraph/shantytown', 12) == RUN
    assert cc.run_id('intigraph/shantytown', 12, 'forgejo') != RUN
    assert cc.run_id('a/b--c', 1) == 'code-change-a--b--c-pr1'   # owner ends at the first --
    for repo, pr in (('a--b/c', 1), ('nobody', 1), ('a/b c', 1), ('a/b', 0), ('a/b', '1')):
        with pytest.raises(job_runs.RunRefused):
            cc.run_id(repo, pr)


# --- every edge, and every refusal before the signer --------------------------

@pytest.mark.parametrize('edge', DEFN['transitions'], ids=lambda t: t['step'])
def test_every_edge_of_the_definition_signs(tmp_path, edge):
    s = Shuttle()
    at(tmp_path, s, edge['from'])
    before = len(s.calls)
    entry = cc.advance(tmp_path, job(tmp_path, 'eph-review-abc123', 'review'), [edge['step']],
                       signer=s)
    assert entry['error'] is None
    assert entry['state'] == edge['to'] == s.runs[RUN]
    assert s.calls[before:] == [('advance', RUN, edge['step'])]
    assert entry['steps'][-1]['job'] == 'eph-review-abc123'


STATES = sorted({t['from'] for t in DEFN['transitions']} | {t['to'] for t in DEFN['transitions']})
ILLEGAL = [(state, step) for state in STATES for step in sorted({t['step'] for t in DEFN['transitions']})
           if not any(t['from'] == state and t['step'] == step for t in DEFN['transitions'])]


@pytest.mark.parametrize('state,step', ILLEGAL)
def test_illegal_transition_is_refused_before_signing(tmp_path, state, step):
    s = Shuttle()
    at(tmp_path, s, state)
    before = len(s.calls)
    entry = cc.advance(tmp_path, job(tmp_path, 'eph-merge-abc123', 'merge'), [step], signer=s)
    assert ('advance', RUN, step) not in s.calls[before:]
    assert entry['state'] == state == s.runs[RUN]
    if any(t['step'] == step and t['to'] == state for t in DEFN['transitions']):
        assert entry['error'] is None       # already there: a replay or join signs nothing
    else:
        assert entry['error'] and step in entry['error']


def test_a_legal_step_is_the_control_for_the_refusals(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'pr-open')
    entry = cc.advance(tmp_path, job(tmp_path, 'eph-task-x1'), ['ci-passed'], signer=s)
    assert (entry['state'], entry['error']) == ('ci-green', None)


# --- one run across jobs ------------------------------------------------------

def test_a_pr_lifecycle_is_one_run_signed_by_three_jobs(tmp_path):
    s = Shuttle()
    task = job(tmp_path, 'eph-task-aaa111')
    review = job(tmp_path, 'eph-review-bbb222', 'review')
    merge = job(tmp_path, 'eph-merge-ccc333', 'merge')
    cc.opened(tmp_path, task, signer=s)
    cc.reviewed(tmp_path, review, 'non-author', 'approve', outcome='auto-merge', ci_seen=True,
                signer=s)
    entry = cc.landed(tmp_path, merge, 'merged', ci_seen=True, signer=s)
    assert entry['state'] == 'merged' == s.runs[RUN]       # deploy/verify left for the driver
    assert [(r['step'], r['job']) for r in entry['steps']] == [
        ('open-pr', 'eph-task-aaa111'), ('ci-passed', 'eph-review-bbb222'),
        ('classify-risk', 'eph-review-bbb222'), ('require-review', 'eph-review-bbb222'),
        ('review', 'eph-review-bbb222'), ('approve', 'eph-review-bbb222'),
        ('merge', 'eph-merge-ccc333')]
    assert [c for c in s.calls if c[0] == 'start'] == [('start', RUN)]
    for rec, steps in ((task, ['open-pr']), (merge, ['merge'])):
        stored = eph.read(tmp_path, rec['name'])
        assert stored['code_change'] == {'run': RUN, 'steps': steps}
        assert stored['shuttle_run']['wasInformedBy'] == RUN


def test_ci_passed_is_signed_once_by_whoever_sees_green_first(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'pr-open')
    review = job(tmp_path, 'eph-review-bbb222', 'review')
    assert cc.observed_ci(tmp_path, review, HEAD, [dict(GREEN[0], status='in_progress')],
                          signer=s) is None
    assert cc.observed_ci(tmp_path, review, 'b' * 40, GREEN, signer=s) is None   # not its head
    assert cc.observed_ci(tmp_path, review, HEAD, GREEN, signer=s)['state'] == 'ci-green'
    entry = cc.landed(tmp_path, job(tmp_path, 'eph-merge-cc', 'merge'), 'enqueued', ci_seen=True,
                      signer=s)
    assert s.advances().count('ci-passed') == 1
    assert entry['error'] and 'enqueue' in entry['error']   # ci-green: not queued yet


def test_a_second_task_job_on_the_same_pr_joins(tmp_path):
    s = Shuttle()
    cc.opened(tmp_path, job(tmp_path, 'eph-task-first1'), signer=s)
    entry = cc.opened(tmp_path, job(tmp_path, 'eph-task-second'), signer=s)
    assert entry['error'] is None and entry['state'] == 'pr-open'
    assert entry['started_by'] == 'eph-task-first1'
    assert s.advances() == ['open-pr']                      # nothing re-signed
    assert [c for c in s.calls if c[0] == 'start'] == [('start', RUN)]
    assert eph.read(tmp_path, 'eph-task-second')['code_change']['run'] == RUN


def test_a_job_with_no_local_record_joins_shuttles_run(tmp_path):
    """Another host started the run: this ledger is empty, shuttle is not."""
    s = Shuttle()
    s.runs[RUN] = 'ci-green'
    entry = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-bb', 'review'), 'none', 'approve',
                        outcome='enqueued', signer=s)
    assert ('start', RUN) not in s.calls
    assert s.advances() == ['classify-risk', 'no-review', 'enqueue']
    assert entry['state'] == 'enqueued' and entry['joined_by'] == ['eph-review-bb']


def test_a_lagging_ledger_adopts_shuttles_state(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'pr-open')
    s.runs[RUN] = 'ci-green'                    # signed, but the ledger write was lost
    entry = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-bb', 'review'), 'non-author',
                        'request-changes', ci_seen=True, signer=s)
    assert entry['resynced_from'] == 'pr-open'
    assert 'ci-passed' not in s.advances()[1:]
    assert entry['state'] == 'ci-green'


def test_the_modify_loop_returns_to_ci_green_and_reviews_again(tmp_path):
    s = Shuttle()
    cc.opened(tmp_path, job(tmp_path, 'eph-task-aaa111'), signer=s)
    first = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-one', 'review'), 'non-author',
                        'request-changes', ci_seen=True, signer=s)
    assert first['state'] == 'ci-green' and first['steps'][-1]['step'] == 'modify'
    second = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-two', 'review'), 'non-author',
                         'approve', outcome='enqueued', ci_seen=True, signer=s)
    assert second['state'] == 'enqueued'
    assert s.advances() == ['open-pr', 'ci-passed', 'classify-risk', 'require-review', 'review',
                            'modify', 'classify-risk', 'require-review', 'review', 'approve']


def test_reject_ends_rejected_with_its_reason(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'ci-green')
    entry = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-rr', 'review'), 'non-author', 'reject',
                        reason='duplicates an open PR', signer=s)
    assert entry['state'] == 'rejected'
    assert entry['steps'][-1]['reason'] == 'duplicates an open PR'
    later = cc.landed(tmp_path, job(tmp_path, 'eph-merge-mm', 'merge'), 'merged', signer=s)
    assert 'terminal' in later['error'] and s.runs[RUN] == 'rejected'


def test_an_approval_that_did_not_enqueue_signs_no_approve(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'ci-green')
    entry = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-uu', 'review'), 'non-author', 'approve',
                        outcome='unarmed', signer=s)
    assert entry['state'] == 'reviewed' and 'approve' not in s.advances()


def test_missing_review_mode_fact_requires_review_and_unknown_refuses(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'ci-green')
    review = job(tmp_path, 'eph-review-qq', 'review')
    refused = cc.reviewed(tmp_path, review, None, 'approve', outcome='enqueued', signer=s)
    assert 'UNKNOWN' in refused['error'] and 'classify-risk' not in s.advances()
    assert eph.read(tmp_path, review['name'])['code_change']['error'] == refused['error']
    # The repo with no fact: review_mode_from_rows says non-author.
    entry = cc.reviewed(tmp_path, review, eph.review_mode_from_rows([]), 'approve',
                        outcome='enqueued', signer=s)
    assert 'require-review' in s.advances() and entry['state'] == 'enqueued'


def test_the_review_mode_none_skips_review(tmp_path):
    s = Shuttle()
    at(tmp_path, s, 'ci-green')
    entry = cc.reviewed(tmp_path, job(tmp_path, 'eph-review-nn', 'review'), 'none', 'approve',
                        outcome='merged', signer=s)
    assert s.advances()[-4:] == ['classify-risk', 'no-review', 'enqueue', 'merge']
    assert entry['state'] == 'merged'


# --- recording never blocks a job --------------------------------------------

class Exploding(Shuttle):
    def advance(self, run, step):
        raise RuntimeError('signer exploded')


def test_a_signer_failure_never_raises(tmp_path):
    assert cc.opened(tmp_path, job(tmp_path, 'eph-task-xx'), signer=Exploding()) is None


def test_a_signer_refusal_is_recorded_and_the_state_holds(tmp_path):
    class Refusing(Shuttle):
        def advance(self, run, step):
            raise job_runs.RunRefused('broker down')
    entry = cc.opened(tmp_path, job(tmp_path, 'eph-task-xx'), signer=Refusing())
    assert entry['state'] == 'authored' and 'broker down' in entry['error']


def test_an_unwritable_ledger_never_raises(tmp_path):
    rec = job(tmp_path, 'eph-task-xx')
    (tmp_path / 'ephemeral' / 'code-change').write_text('a file, not a directory')
    assert cc.opened(tmp_path, rec, signer=Shuttle()) is None


def test_runs_off_records_nothing(tmp_path):
    rec = job(tmp_path, 'eph-task-xx')
    assert cc.opened(tmp_path, rec) is None
    assert cc.reviewed(tmp_path, rec, 'none', 'approve', outcome='enqueued') is None
    assert not (tmp_path / 'ephemeral' / 'code-change').exists()
    assert 'code_change' not in eph.read(tmp_path, 'eph-task-xx')


def test_ci_green_needs_every_latest_check_green():
    assert cc.ci_green(GREEN)
    assert not cc.ci_green([])
    assert not cc.ci_green(None)
    assert not cc.ci_green([dict(GREEN[0], conclusion='failure')])
    rerun = dict(GREEN[0], id=2, status='queued', conclusion=None, started_at=None)
    assert not cc.ci_green([*GREEN, rerun])


# --- the wiring: publication, review report ----------------------------------

def test_a_verified_publication_opens_the_pr_run(tmp_path, monkeypatch):
    from shantytown import pr_preflight as preflight, publication_receipt as receipts
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    rec = dict(name='eph-task-abc123', job='task', state=eph.LIVE, administrator='sattler',
               repo='intigraph/shantytown', workspace=str(workspace))
    eph.write(tmp_path, rec)
    receipt = dict(repo=rec['repo'], pr=12, branch='wt/eph-task-abc123', head=HEAD, verified=True)
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    monkeypatch.setattr(preflight, 'git', lambda ws, *args:
                        'https://github.com/intigraph/shantytown.git' if args[0] == 'remote'
                        else HEAD if args[0] == 'rev-parse' else 'wt/eph-task-abc123')
    s = Shuttle()
    monkeypatch.setattr(job_runs, 'signer_for', lambda rec: s)
    api = lambda path: {'number': 12, 'head': {'sha': HEAD, 'ref': 'wt/eph-task-abc123',
                                              'repo': {'full_name': rec['repo']}}}
    assert receipts.merge(tmp_path, rec['name'], api=api) == 'publication recorded'
    assert cc.read(tmp_path, RUN)['state'] == 'pr-open'
    assert eph.read(tmp_path, rec['name'])['code_change'] == {'run': RUN, 'steps': ['open-pr']}


class _Args:
    def __init__(self, root):
        self.root = str(root)


def _quipu_reader(rows):
    def reader(root, name, params, **kw):
        assert name == eph.REVIEW_MODE_QUERY and params == {'repo': 'intigraph/shantytown'}
        if isinstance(rows, Exception):
            raise rows
        return rows
    return reader


@pytest.mark.parametrize('rows,steps', [
    ([], ['classify-risk', 'require-review', 'review', 'approve']),
    ([{'mode': 'none'}], ['classify-risk', 'no-review', 'enqueue']),
    (TimeoutError('quipu'), []),
])
def test_the_review_report_reads_the_policy_and_ci(tmp_path, rows, steps):
    from shantytown import cli
    s = Shuttle()
    at(tmp_path, s, 'pr-open')
    review = job(tmp_path, 'eph-review-bbb222', 'review')
    gh = lambda path: {'check_runs': GREEN} if path.endswith(f'{HEAD}/check-runs?per_page=100') else {}
    entry = cli._spawn_code_change_review(_Args(tmp_path), review, 'approve', HEAD, 'auto-merge',
                                          'looks right', reader=_quipu_reader(rows), gh=gh,
                                          signer=s)
    if steps:
        assert s.advances()[1:] == ['ci-passed', *steps]
    else:
        assert 'UNKNOWN' in entry['error'] and s.advances() == ['open-pr']


def test_the_review_report_never_raises(tmp_path):
    from shantytown import cli
    review = job(tmp_path, 'eph-review-bbb222', 'review')
    def gh(path):
        raise OSError('network')
    exploding = Exploding()
    exploding.runs[RUN] = 'ci-green'            # so the signer is actually reached
    assert cli._spawn_code_change_review(_Args(tmp_path), review, 'approve', HEAD, 'enqueued', '',
                                         reader=_quipu_reader([]), gh=gh,
                                         signer=exploding) is None


# --- the real shuttle CLI: the signed sequence verifies ------------------------

def _shuttle_python():
    exe = shutil.which('shuttle')
    if not exe:
        return None
    first = Path(os.path.realpath(exe)).read_text(errors='replace').splitlines()[:1]
    py = first[0][2:].strip() if first and first[0].startswith('#!') else ''
    return py if py and Path(py).is_file() else None


_VERIFY = r"""
import json, sys
from pathlib import Path
from shuttle import signing, export
log, key_dir, run_id, tamper = sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "1"
events = [r for r in map(json.loads, open(log)) if r.get("type") == "transition" and r["run"] == run_id]
ok = []
for e in events:
    pk = signing.public_key_hex(e["agent"], key_dir)
    sig = ("00" * 64) if tamper else e["signature"]
    ok.append(signing.verify_transition(pk, sig, export.run_iri(run_id), e["step"],
                                        e["from"], e["to"], e["at"], e["agent"]))
print(json.dumps({"steps": [e["step"] for e in events], "ok": ok}))
"""


@pytest.mark.skipif(_shuttle_python() is None, reason='shuttle CLI not installed')
def test_real_shuttle_signs_one_pr_run_that_verifies(tmp_path, monkeypatch):
    state, keys = tmp_path / 'state', tmp_path / 'keys'
    monkeypatch.setenv('SHUTTLE_STATE_DIR', str(state))
    monkeypatch.setenv('SHUTTLE_KEY_DIR', str(keys))    # a test key, never the crew's
    subprocess.run(['shuttle', 'keys', 'init', 'admin'], check=True, capture_output=True,
                   timeout=60)
    root = tmp_path / 'root'

    def signer():                     # each job gets its own signer, as in production
        return job_runs.RegisteredKeySigner(identity='admin', binary=shutil.which('shuttle'))

    cc.opened(root, job(root, 'eph-task-aaa111'), signer=signer())
    cc.opened(root, job(root, 'eph-task-second'), signer=signer())        # joins
    cc.reviewed(root, job(root, 'eph-review-one', 'review'), 'non-author', 'request-changes',
                ci_seen=True, signer=signer())
    cc.reviewed(root, job(root, 'eph-review-two', 'review'), 'non-author', 'approve',
                outcome='auto-merge', signer=signer())
    entry = cc.landed(root, job(root, 'eph-merge-ccc333', 'merge'), 'merged', signer=signer())
    assert entry['error'] is None and entry['state'] == 'merged'
    assert signer().status(RUN) == 'merged'
    assert len({r['job'] for r in entry['steps']}) == 4

    log = next(state.glob('*.jsonl'))

    def verify(tamper):
        out = subprocess.run([_shuttle_python(), '-I', '-c', _VERIFY, str(log), str(keys), RUN,
                              '1' if tamper else '0'],
                             capture_output=True, text=True, timeout=60, check=True)
        return json.loads(out.stdout)

    good = verify(False)
    assert good['steps'] == [r['step'] for r in entry['steps']] == [
        'open-pr', 'ci-passed', 'classify-risk', 'require-review', 'review', 'modify',
        'classify-risk', 'require-review', 'review', 'approve', 'merge']
    assert all(good['ok'])
    assert not any(verify(True)['ok'])                  # the check can say no
    # shuttle itself refuses the illegal step, not only st's mirror of it.
    with pytest.raises(job_runs.RunRefused):
        signer().advance(RUN, 'open-pr')
