"""code_change — ONE Shuttle run of st-code-change-v1 per (repo, PR).

Each ephemeral job is its own run (job_runs), so a PR's life was scattered
across a task run, a review run and a merge run with nothing tying them
together: "who opened it, who saw CI green, who approved, who merged" had no
single signed record. This module keeps one run per PR, named from the PR
itself so every job finds the same run without a shared lookup service:

- the task job's verified publication starts the run (or joins it, when an
  earlier job on the same PR already did) and signs `open-pr`;
- whichever job first sees complete green CI at the exact head signs
  `ci-passed`;
- the review job signs `classify-risk`, then `require-review` or `no-review`
  from the repo's Quipu review mode, then `review` and its verdict step;
- the merge job signs `merge`. `deploy` and `verify` belong to the driver, so
  the run deliberately stays open at `merged`.

Each job signs only what it witnessed, from wherever the run actually is:
a step the definition does not allow from the current state is refused BEFORE
the signer is asked, and the refusal is recorded instead of raised. Recording
never blocks a job, the same contract as `ephemeral.run_begin/step/end`.

Shuttle owns the truth. The per-PR ledger here is a cache of what st signed
and which job signed it; a lagging ledger adopts shuttle's folded state.
"""
from __future__ import annotations

from . import publication_providers as providers
import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from . import job_definitions, job_run_compat, job_runs

DEFINITION = job_definitions.NAMES['code-change']
GREEN = ('success', 'neutral', 'skipped')
#: The review mode outcomes the classification can sign. Anything else,
#: including an unreadable policy, is UNKNOWN and refuses the classification.
REVIEW_MODES = ('non-author', 'none')
_SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')


def run_id(repo: str, pr: int, forge: str = 'github') -> str:
    """The PR's run name: deterministic, so a second job JOINS rather than
    starting a rival run. `--` cannot appear in a GitHub owner, which keeps
    owner and repository unambiguous; the charset stays IRI-safe for export."""
    owner, _, name = (repo or '').partition('/')
    if (not _SEGMENT.fullmatch(owner) or not _SEGMENT.fullmatch(name) or '--' in owner
            or type(pr) is not int or pr < 1):
        raise job_runs.RunRefused(f'no code-change run name for {repo!r}#{pr!r}')
    prefix = 'code-change' if forge in (None, providers.DEFAULT) else f'code-change-{forge}'
    return f'{prefix}-{owner}--{name}-pr{pr}'


def definition(expected: str | None = None) -> tuple[dict, str | None]:
    """The lifecycle and, in Quipu mode, the pinned digest it was read at."""
    if not job_runs.quipu_definitions_enabled():
        return job_run_compat.CODE_CHANGE, None
    try:
        return job_definitions.resolve('code-change', expected=expected)
    except job_definitions.DefinitionUnavailable as exc:
        raise job_runs.RunRefused(str(exc)) from exc


def _edges(defn: dict) -> dict:
    """step -> (from, to). Every step of this definition has one source state;
    a definition where that stops holding cannot be planned against."""
    edges = {}
    for t in defn['transitions']:
        if t['step'] in edges:
            raise job_runs.RunRefused(f"step {t['step']!r} has more than one edge")
        edges[t['step']] = (t['from'], t['to'])
    return edges


def remaining(defn: dict, state: str, steps: list[str]) -> list[str]:
    """The suffix of `steps` still to sign from `state`.

    A job replays its whole intended sequence; when an earlier job (or an
    earlier attempt of this one) already signed a prefix, only the rest is
    signed. A state the sequence never passes through returns the sequence
    unchanged, so its first step is refused by `next_state` with the reason.
    """
    edges = _edges(defn)
    if not steps:
        return []
    for i, step in enumerate(steps):
        if step not in edges:
            return steps[i:]
        if edges[step][0] == state:
            return steps[i:]
    return [] if edges.get(steps[-1], (None, None))[1] == state else steps


def ci_green(checks) -> bool:
    """Complete green CI at one head: at least one check, and the newest run
    of every check finished green. A pending rerun is never hidden behind an
    older green (see ephemeral.latest_check_runs)."""
    from .ephemeral import latest_check_runs
    if not isinstance(checks, list) or not checks:
        return False
    return all(isinstance(c, dict) and c.get('status') == 'completed'
               and c.get('conclusion') in GREEN for c in latest_check_runs(checks))


# --- the per-PR ledger ------------------------------------------------------

def _dir(root) -> Path:
    from .ephemeral import ledger_dir
    return ledger_dir(root) / 'code-change'


def path(root, run: str) -> Path:
    return _dir(root) / f'{run}.json'


def read(root, run: str) -> dict | None:
    try:
        return json.loads(path(root, run).read_text())
    except FileNotFoundError:
        return None


def _write(root, entry: dict) -> None:
    p = path(root, entry['run'])
    tmp = p.with_suffix('.json.tmp')
    with tmp.open('w') as stream:
        stream.write(json.dumps(entry, indent=2, sort_keys=True))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, p)


@contextmanager
def _lock(root, run: str):
    """Two jobs on one PR (a task job's publication racing a review report)
    serialize here, so neither signs from a state the other just left."""
    d = _dir(root)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f'.{run}.lock', 'w') as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# --- begin-or-join, then sign -----------------------------------------------

def _shuttle_state(signer, run: str) -> str | None:
    status = getattr(signer, 'status', None)
    if status is None:
        return None
    try:
        return status(run)
    except job_runs.RunRefused:
        return None


def _join(entry: dict, defn: dict, signer, job: str) -> None:
    """Start the PR's run, or join the one shuttle already holds."""
    actual = _shuttle_state(signer, entry['run'])
    if entry.get('state') is None and actual is None:
        try:
            signer.start(defn, entry['run'])
            entry.update(state=defn['initial'], started_by=job)
            return
        except job_runs.RunRefused as exc:
            # A concurrent job on another host started it first: join that.
            if 'already exists' not in str(exc):
                raise
            actual = _shuttle_state(signer, entry['run'])
            if actual is None:
                raise
    if actual is None or actual == entry.get('state'):
        return
    if entry.get('state') is not None:
        path_ = job_runs._path_between(defn, entry['state'], actual)
        if path_ is None:               # shuttle cannot be behind st's own record
            raise job_runs.RunRefused(f"shuttle state {actual!r} is unreachable from "
                                      f"the recorded {entry['state']!r}")
        entry['resynced_from'] = entry['state']
    entry['state'] = actual
    entry.setdefault('joined_by', [])
    if job not in entry['joined_by'] and entry.get('started_by') != job:
        entry['joined_by'].append(job)


def _signed(rec: dict, root, repo: str, pr: int, steps: list[str], signer,
            reason: str | None, now) -> dict:
    run = run_id(repo, pr, rec.get('forge') or 'github')
    job = rec.get('name') or '?'
    with _lock(root, run):
        entry = read(root, run) or {'run': run, 'definition': DEFINITION, 'repo': repo, 'pr': pr,
                                    'state': None, 'steps': [], 'error': None}
        try:
            defn, digest = definition(entry.get('definition_digest'))
            if digest:
                entry['definition_digest'] = digest
            _join(entry, defn, signer, job)
            for name in remaining(defn, entry['state'], steps):
                try:
                    to_state = job_runs.next_state(defn, entry['state'], name)
                    signer.advance(run, name)
                except job_runs.RunRefused as exc:
                    raise job_runs.RunRefused(f'{name} refused: {exc}') from None
                row = {'step': name, 'from': entry['state'], 'to': to_state, 'job': job,
                       'signer': f'{type(signer).__name__}:{signer.identity}', 'at': now()}
                if reason and to_state in defn['terminal']:
                    row['reason'] = reason[:500]
                entry['steps'].append(row)
                entry['state'] = to_state
                _write(root, entry)     # each signed step at once, like job_runs.end
            entry['error'] = None
        except job_runs.RunRefused as exc:
            entry['error'] = f'{job}: {exc}'[:400]
        _write(root, entry)
        return entry


def _link(root, rec: dict, entry: dict) -> None:
    """The job's own run names the PR run it informed (prov:wasInformedBy)."""
    from . import ephemeral as eph
    mine = [s['step'] for s in entry.get('steps', []) if s.get('job') == rec.get('name')]
    with eph.lock(root):
        current = eph.read(root, rec['name'])
        if current is None:
            return
        link = dict(current.get('code_change') or {}, run=entry['run'], steps=mine)
        if entry.get('error'):
            link['error'] = entry['error']
        else:
            link.pop('error', None)
        current['code_change'] = link
        run = current.get('shuttle_run')
        if isinstance(run, dict):
            informed = run.get('wasInformedBy')
            if informed is None:
                run['wasInformedBy'] = entry['run']
            elif isinstance(informed, str) and informed != entry['run']:
                run['wasInformedBy'] = [informed, entry['run']]
            elif isinstance(informed, list) and entry['run'] not in informed:
                run['wasInformedBy'] = [*informed, entry['run']]
        eph.write(root, current, _run_update=True)


def advance(root, rec: dict, steps: list[str], *, signer=None, reason: str | None = None,
            now=None) -> dict | None:
    """Begin-or-join `rec`'s PR run and sign what is left of `steps`.

    NEVER raises: a job must still report and tear down when Shuttle, the
    definition registry or the ledger is unavailable. Every failure is left on
    the per-PR ledger (or, failing that, nowhere) and None is returned.
    """
    try:
        repo, pr = rec.get('repo'), rec.get('pr')
        if signer is None:
            signer = job_runs.signer_for(rec)
        if signer is None:
            # Runs off (SHANTY_JOB_RUNS=none, the suite's negative control) or
            # no shuttle: the job's own shuttle_run already says why.
            return None
        entry = _signed(rec, root, repo, pr, steps, signer, reason, now or time.time)
        _link(root, rec, entry)
        return entry
    except Exception:  # noqa: BLE001 - recording a run must never cost a job its ending
        return None


# --- what each job witnessed ------------------------------------------------

def opened(root, rec: dict, **kw) -> dict | None:
    """A verified publication: the PR exists. A job on an existing PR joins."""
    return advance(root, rec, ['open-pr'], **kw)


def observed_ci(root, rec: dict, head: str, checks, **kw) -> dict | None:
    """Complete green CI at exactly the job's head signs `ci-passed`; anything
    less signs nothing (pending or red CI is not a refusal, just not yet)."""
    if not head or head != rec.get('head') or not ci_green(checks):
        return None
    return advance(root, rec, ['ci-passed'], **kw)


def review_steps(mode: str | None, verdict: str, *, enqueued: bool) -> list[str]:
    """The review job's sequence from ci-green. UNKNOWN mode refuses: no
    classification is signed on a policy nobody could read."""
    if mode not in REVIEW_MODES:
        raise job_runs.RunRefused('repo review mode UNKNOWN; risk classification refused')
    if mode == 'none':
        return ['classify-risk', 'no-review', *(['enqueue'] if enqueued else [])]
    tail = {'approve': ['approve'] if enqueued else [],
            'request-changes': ['modify'], 'reject': ['reject']}.get(verdict)
    if tail is None:
        raise job_runs.RunRefused(f'review verdict {verdict!r} advances no code-change step')
    return ['classify-risk', 'require-review', 'review', *tail]


def reviewed(root, rec: dict, mode: str | None, verdict: str, *, outcome: str | None = None,
             ci_seen: bool = False, reason: str | None = None, **kw) -> dict | None:
    """The review job's steps. `outcome` is what its enqueue action did
    (enqueued, auto-merge or merged); approve signs only when it enqueued.
    `ci_seen` means the job itself read complete green CI at its exact head.
    On a modify loop the run returns to ci-green and the next review replays
    the same sequence from there."""
    enqueued = outcome in ('enqueued', 'auto-merge', 'merged')
    if kw.get('signer') is None and job_runs.signer_for(rec) is None:
        return None                     # runs off: record nothing, as advance does
    try:
        steps = review_steps(mode, verdict, enqueued=enqueued)
    except job_runs.RunRefused as exc:
        return _refuse(root, rec, str(exc))
    if ci_seen:
        steps = ['ci-passed', *steps]
    if outcome == 'merged' and enqueued and steps[-1] in ('approve', 'enqueue'):
        steps.append('merge')           # already merged when it read back: it saw it
    return advance(root, rec, steps, reason=reason, **kw)


def landed(root, rec: dict, outcome: str, *, ci_seen: bool = False, **kw) -> dict | None:
    """The merge job's steps: `merge` from enqueued. A no-review PR the merge
    job itself queued signs `enqueue` first; nothing else is claimed."""
    steps = {'merged': ['enqueue', 'merge'], 'enqueued': ['enqueue']}.get(outcome)
    if steps is None:
        return None
    if ci_seen:
        advance(root, rec, ['ci-passed'], **kw)
    return advance(root, rec, steps, **kw)


def _refuse(root, rec: dict, why: str) -> dict | None:
    """Record a refusal that happens before any signer could be asked."""
    try:
        run = run_id(rec.get('repo'), rec.get('pr'), rec.get('forge') or 'github')
        with _lock(root, run):
            entry = read(root, run) or {'run': run, 'definition': DEFINITION,
                                        'repo': rec.get('repo'), 'pr': rec.get('pr'),
                                        'state': None, 'steps': [], 'error': None}
            entry['error'] = f"{rec.get('name') or '?'}: {why}"[:400]
            _write(root, entry)
        _link(root, rec, entry)
        return entry
    except Exception:  # noqa: BLE001 - same never-raise contract as advance
        return None
