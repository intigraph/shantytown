"""Forge-aware lifecycle reads and one-shot native landing."""
from . import publication_providers as providers
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit

from . import classifier_currency
from . import ephemeral as eph
from .pr_preflight import ForgejoAPI
from .pr_events import LANDING_REFUSED, LANDING_UNKNOWN
from .pr_auto_merge import Vetoed
from .deployment_values import forge_value


def api(rec, github, *, environ=None):
    provider = providers.lookup(rec.get('forge', 'github'))
    if not provider:
        raise eph.Refused('unknown job forge')
    if provider.cli_transport:
        return github
    env = os.environ if environ is None else environ
    host = urlsplit(forge_value('URL', env)).hostname
    if not host:
        raise eph.Refused('forge lifecycle requires SHANTY_FORGE_URL')
    return ForgejoAPI(host, environ=env)


# Forgejo spells GitHub's CHANGES_REQUESTED as REQUEST_CHANGES.
_REVIEW_STATE = {'APPROVED': 'APPROVED', 'REQUEST_CHANGES': 'CHANGES_REQUESTED'}
_PAGE = 50
_STATUS_PAGES = 40
_STATUS_STATES = ('success', 'pending', 'warning', 'failure', 'error')


def _complete(rows, what):
    if not isinstance(rows, list) or len(rows) >= _PAGE or any(not isinstance(r, dict) for r in rows):
        raise eph.Refused(f'forge landing: complete {what} history is unproved')
    return rows


def commit_status(repo, head, request):
    """Every latest status of this commit, in the shape of Forgejo's combined status.

    Forgejo's own `commits/{sha}/status` computes `state` and `total_count`
    from the ONE page it returns: 30 rows by default, 50 at most, newest first.
    A check that failed early leaves that page once enough others report after
    it, and the answer is still success. So read every row, keep the newest per
    context, and refuse unless the number of rows is the number the forge
    itself counted. `highestindex` is Forgejo's name for oldest first: a status
    that arrives during the read lands at the end and moves no other row.
    """
    if not eph._REPO.fullmatch(repo) or not eph._SHA.fullmatch(head):
        raise eph.Refused('invalid forge status identity')
    rows, seen = [], set()
    for page in range(1, _STATUS_PAGES + 1):
        batch, total = request(f'repos/{repo}/commits/{head}/statuses'
                               f'?sort=highestindex&limit={_PAGE}&page={page}', counted=True)
        # An empty history can come back as null.
        batch = [] if batch is None else batch
        if not isinstance(batch, list) or type(total) is not int:
            raise eph.Refused('forge status inventory is unreadable or uncounted')
        for row in batch:
            if (not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] in seen
                    or not isinstance(row.get('context'), str) or not row['context'].strip()
                    or row.get('status') not in _STATUS_STATES
                    or not str(row.get('url', '')).endswith('/statuses/' + head)):
                raise eph.Refused('forge status row is repeated or unproved')
            seen.add(row['id'])
            rows.append(row)
        # A forge may cap a page below the limit, so a short page proves
        # nothing; only the count or an empty page ends the read.
        if not batch or len(rows) >= total:
            break
    if len(rows) != total:
        raise eph.Refused(f'forge status inventory is incomplete: {len(rows)} of {total}')
    latest = {}
    for row in sorted(rows, key=lambda r: r['id']):
        latest[row['context']] = row
    states = {row['status'] for row in latest.values()}
    state = ('failure' if states & {'failure', 'error'} else 'pending' if not states or 'pending' in states
             else 'success' if states == {'success'} else 'warning')
    return dict(sha=head, state=state, total_count=len(latest), statuses=list(latest.values()))


def outstanding_change_request(repo, pr, head, request):
    """The st review veto (ruling B, shared with the GitHub gate) on Forgejo.

    Reuses eph.review_verdicts and eph.outstanding_change_request unchanged.
    Forgejo comments carry no author association, so an APPROVE comment cannot
    be proved inside and clears nothing; a REQUEST CHANGES comment still
    blocks. Signed-verdict history is a GitHub-path read and is not consulted.
    """
    reviews = _complete(request(f'repos/{repo}/pulls/{pr}/reviews?limit={_PAGE}'), 'review')
    comments = _complete(request(f'repos/{repo}/issues/{pr}/comments?limit={_PAGE}'), 'comment')
    github_reviews = [dict(state=_REVIEW_STATE.get(r.get('state')), commit_id=r.get('commit_id'),
                           submitted_at=r.get('submitted_at'), user=r.get('user'))
                      for r in reviews if not r.get('dismissed')]
    change_comments = [dict(body=c.get('body'), created_at=c.get('created_at'),
                            author_association='MEMBER')
                       for c in comments
                       if (c.get('body') or '').lstrip().upper().startswith('REQUEST CHANGES')]
    return eph.outstanding_change_request(
        head, eph.review_verdicts(github_reviews, change_comments))


class MergeHeld(Vetoed):
    """An operator hold, or a classifier not proved current, stops this landing
    for now. It is never a settled outcome: the caller offers the same landing
    again once the hold is lifted."""

    def __init__(self, reason, *, unreadable=False, person=False, waits=False, used=False):
        super().__init__(reason)
        self.unreadable = unreadable
        #: Nothing but somebody's decision moves it, so the drain files an item.
        self.person = person
        #: As in hold_release.Open, for the caller that has just removed a label.
        self.waits, self.used = waits, used


def refuse_held(repo):
    """Raise MergeHeld while an operator hold names every repository or this one.

    The holds are the files the ordinary PR lane already honors. Landings here
    read only the PR's labels, so one merged minutes after an operator had held
    the repository. lstat, not exists(): a dangling link is still a hold. Any
    error except absence holds too, and the file's text is never reported.
    """
    directory = Path.home() / '.local/state/merge-hold'
    for name in ('ALL', 'forgejo-' + repo.replace('/', '-')):
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise MergeHeld(f'operator hold {name} unreadable ({type(error).__name__})',
                            unreadable=True) from None
        raise MergeHeld(f'operator merge hold {name} present')


def _open_at(repo, pr, head, request):
    """The PR as the forge has it now: open at this head, no draft, no hold label."""
    info = request(f'repos/{repo}/pulls/{pr}')
    if (info.get('number') != pr or info.get('state') != 'open' or info.get('merged')
            or (info.get('head') or {}).get('sha') != head
            or any((info.get(side, {}).get('repo') or {}).get('full_name') != repo
                   for side in ('head', 'base'))):
        raise eph.Refused('forge landing PR/head/hold binding unproved')
    labels = info.get('labels')
    if (type(info.get('draft')) is not bool or not isinstance(labels, list)
            or any(not isinstance(x, dict) or not isinstance(x.get('name'), str) for x in labels)):
        # An answer without them read as "no draft and no hold" and was landed.
        raise MergeHeld('draft state or labels of the PR UNKNOWN: the forge did not give them', unreadable=True)
    if info['draft'] or {x['name'].casefold() for x in labels} & {'hold', 'do-not-merge'}:
        # This forge has no head-pinned queue to hand the PR to, so an approve
        # never releases a review hold here as it does on GitHub.
        raise eph.Refused('forge landing refused: the PR is a draft or carries a hold; '
                          'a person marks it ready and lifts the hold')
    return info


def _preflight(repo, pr, head, request):
    """The PR, hold, complete-green and veto checks every landing makes first."""
    if not eph._REPO.fullmatch(repo) or type(pr) is not int or pr < 1 or not eph._SHA.fullmatch(head):
        raise eph.Refused('invalid forge landing identity')
    refuse_held(repo)
    info = _open_at(repo, pr, head, request)
    status = commit_status(repo, head, request)
    if status.get('sha') != head or status.get('state') != 'success' or not status.get('statuses'):
        raise eph.Refused('forge combined status is not complete green')
    standing = outstanding_change_request(repo, pr, head, request)
    if standing:
        raise eph.Refused(f'forge landing refused: {standing}')
    return info


def refuse_rejected(repo, pr, head, reviews):
    """Raise MergeHeld while a recorded or running review stops this head.

    Held, never settled: the later APPROVE that lifts a rejection, or the
    result that a hold waits for, must find this landing still on offer.
    """
    why, unknown = reviews(repo, pr, head)
    if why:
        raise MergeHeld(why, unreadable=unknown)


def refuse_unreviewed(info, required, git=None):
    """Raise while this head needs its first independent review or a hold stands.

    A review that is required and not there: ReviewRequired, so that the caller
    starts it as for a GitHub head. A hold in a record that was not released, and
    everything UNKNOWN: held and offered again."""
    from . import required_review
    from .pr_auto_merge import ReviewRequired
    state, why = required(info, git)
    if state == required_review.REQUIRED:
        raise ReviewRequired(why)
    if state:
        raise MergeHeld(why, unreadable=state == required_review.UNKNOWN, **{
            key: getattr(why, key, False) for key in ('person', 'waits', 'used')})


def _git(checkout, run):
    def read(*args):
        done = run(['git', '-C', str(checkout), *args], capture_output=True, text=True, timeout=60)
        if done.returncode:
            raise eph.Refused(f'git {args[0]} failed: {_why(done)}')
        return done.stdout
    return read


def _fetched_git(repo, checkout, request, info, run):
    """git in the shared checkout, which gets the base and head on first use.

    A landing whose review is proved asks git nothing, so it needs no checkout.
    A failed fetch raises inside the read that wanted it, which makes it UNKNOWN."""
    ready = []

    def read(*args):
        if not ready:
            ready.append(_git(_checkout(repo, checkout, request, info, run), run))
        return ready[0](*args)
    return read


def _helper():
    helper = Path.home() / '.local/share/aegis-exec-src/scripts/pr-risk.py'
    from .deployment_values import fleet_script
    try:
        return fleet_script('scripts/pr-risk.py', helper)
    except ValueError as error:
        raise eph.Refused(f'forge landing helper unusable: {error}') from error


def _last_look(repo, pr, head, info, git, *, checkout, records, reviews, required, request, run):
    """Every gate again, right before the execute, for both landings.

    One function, so that no landing can have fewer of them: one lane proved the
    classifier before minutes of work and never after it, and the other never did.
    Slow reads come first. A hold is what a person sets to stop a landing that is
    under way, so the label and the hold files are read after everything else."""
    _check_currency(Path(records))
    refuse_rejected(repo, pr, head, reviews)
    fresh = _open_at(repo, pr, head, request)
    if fresh['base'].get('sha') != info['base'].get('sha'):
        # The base moved, and its new list of protected paths is not fetched yet.
        git = _fetched_git(repo, checkout, request, fresh, run)
    refuse_unreviewed(fresh, required, git)
    _open_at(repo, pr, head, request)
    refuse_held(repo)


def land(repo, pr, head, *, checkout, records, reviews, required, dry_run=False, request=None,
         run=subprocess.run):
    """The native helper owns CI, review, holds and serialized landing policy.

    It reads the forge only. A rejection that stands on the tracker, and a review
    that was asked for and never ran, are invisible to it: a review event under
    policy `none` merged both. So `reviews` and `required` are asked as in
    land_ci_green, first and again before the execute, and no caller can leave
    them out. The landing of a review job's own APPROVE binds that APPROVE in them.
    """
    request = request or api({'forge': 'forgejo'}, None)
    info = _preflight(repo, pr, head, request)
    refuse_rejected(repo, pr, head, reviews)
    # The list of protected paths needs a fetch, and a preview writes nothing.
    git = None if dry_run else _fetched_git(repo, checkout, request, info, run)
    refuse_unreviewed(info, required, git)
    helper = _helper()
    # Read-only deployment copies do not carry an executable bit.
    argv = [sys.executable, str(helper), 'merge', '--forge', 'forgejo', '--repo', repo,
            '--pr', str(pr), '--expected-head', head]
    if dry_run:
        # The drain admits only dry-run among preview states; any other name
        # made every Forgejo landing preview look like a refusal.
        return 'dry-run', (f'would land forge {repo}#{pr}@{head} through pr-risk, '
                           'unless it changes a protected path without a review')
    _last_look(repo, pr, head, info, git, checkout=checkout, records=records, reviews=reviews,
               required=required, request=request, run=run)
    try:
        result = run([*argv, '--execute'], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return _read_back(repo, pr, head, request, 'native landing timed out')
    if result.returncode:
        if _http_405(result):
            return _read_back(repo, pr, head, request, 'native landing HTTP 405', refused=True)
        raise eph.Refused('forge native landing refused or UNKNOWN; inspect helper result')
    state, receipt = _read_back(repo, pr, head, request, 'native landing acknowledgement')
    return state, receipt + '; exact-main CI remains a handoff'


def landing_author(environ=None):
    """The st agent name a ci-green landing classifies and merges as. It is a
    deployment's own job identity, so it is configured, never guessed: a record
    under a wrong author binds its review history to work that never ran."""
    author = (os.environ if environ is None else environ).get('SHANTY_LANDING_AUTHOR', '')
    if not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', author):
        raise eph.Refused('forge ci-green landing requires SHANTY_LANDING_AUTHOR (an st agent name)')
    return author


class LandingSettled(eph.Refused):
    """A native landing that ends here: recorded once and never retried."""

    def __init__(self, outcome, detail, *, triage=False):
        super().__init__(detail)
        self.outcome = outcome
        self.triage = triage


def _last_json(text):
    for line in reversed((text or '').splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _why(result):
    lines = [x for x in (result.stderr or '').splitlines() if x.strip()]
    return (lines[-1] if lines else f'exit {result.returncode}')[:200]


def _checkout(repo, checkout, request, info, run):
    """Fetch the PR's base and head into the shared checkout. classify never
    fetches by itself, so without this it refuses every head it has not seen."""
    from .forgejo import parse_remote
    if checkout is None or not (Path(checkout) / '.git').exists():
        raise eph.Refused(f'forge ci-green landing needs a local checkout of {repo}')
    origin = run(['git', '-C', str(checkout), 'remote', 'get-url', 'origin'],
                 capture_output=True, text=True, timeout=30)
    remote = parse_remote(origin.stdout.strip()) if not origin.returncode else None
    hosts = getattr(request, 'origin_hosts', None)
    # A checkout whose origin is another repository or forge would classify
    # someone else's objects under this PR's name.
    if (remote is None or f'{remote[1]}/{remote[2]}' != repo
            or hosts is not None and remote[0].lower() not in hosts):
        raise eph.Refused(f'checkout {checkout} origin is not {repo} on the configured forge')
    base = (info.get('base') or {}).get('ref')
    if not isinstance(base, str) or not base or base.startswith('-'):
        raise eph.Refused('forge PR base branch is unproved')
    fetched = run(['git', '-C', str(checkout), 'fetch', '--no-tags', '--quiet', 'origin',
                   f'refs/heads/{base}', f'refs/pull/{info["number"]}/head'],
                  capture_output=True, text=True, timeout=300)
    if fetched.returncode:
        raise eph.Refused(f'fetch of {repo} base and PR head failed: {_why(fetched)}')
    return Path(checkout)


def _http_405(result):
    return bool(re.search(r'\bHTTP(?: Error)?[ :]+405\b', _why(result), re.IGNORECASE))


def _read_back(repo, pr, head, request, why, *, refused=False):
    """Lost reply or refused write: record what the forge now says, never retry."""
    try:
        fresh = request(f'repos/{repo}/pulls/{pr}') or {}
        got = (fresh.get('head') or {}).get('sha')
        bound = (fresh.get('number') == pr and got == head
                 and all((fresh.get(side, {}).get('repo') or {}).get('full_name') == repo
                         for side in ('head', 'base')))
        if bound and fresh.get('merged') is True:
            return 'merged', f'forge {repo}#{pr} merged at pinned head {head} ({why}; read back merged)'
    except Exception as error:  # the read-back is the record; its failure is too
        raise LandingSettled(LANDING_UNKNOWN, f'{why}; PR state UNKNOWN ({type(error).__name__}); no retry') from None
    detail = (f'{why}; PR read back state={fresh.get("state")} '
              f'merged={fresh.get("merged")} head={got}; no retry')
    if bound and refused and fresh.get('state') == 'open' and fresh.get('merged') is False:
        raise LandingSettled(LANDING_REFUSED, detail, triage=True)
    raise LandingSettled(LANDING_UNKNOWN, detail)


_PAUSE = 'classifier-paused-since'


def _pause_since(records):
    try:
        since = int((records / _PAUSE).read_text())
        if since <= 0:
            raise ValueError('invalid pause timestamp')
        return since
    except FileNotFoundError:
        return 0


def landing_metrics(root):
    from .pr_events import ledger_path
    try:
        since = _pause_since(ledger_path(root).parent / 'pr-risk-records')
    except (OSError, ValueError):
        return '# forge landing pause UNKNOWN\n'
    name = 'st_forge_landing_paused_since_seconds'
    return f'# TYPE {name} gauge\n{name}{{reason="classifier-currency"}} {since}\n'


def _check_currency(records):
    from .files import write_json_atomic
    revision, currency = classifier_currency.read(_helper())
    marker = records / _PAUSE
    try:
        if revision is not None:
            marker.unlink(missing_ok=True)
            return
        # The event lock serializes drains. Repeated attempts, even for
        # different PRs, must not restart the clock for the same classifier.
        if not _pause_since(records):
            records.mkdir(parents=True, exist_ok=True)
            write_json_atomic(marker, int(time.time()))
    except (OSError, ValueError) as error:
        raise MergeHeld(f'classifier-currency: pause state UNKNOWN ({error})', unreadable=True) from error
    raise MergeHeld(f'classifier-currency: {currency}', unreadable=True)


def refresh_pause(records):
    # The original PR may have closed before the execution copy caught up.
    if (records / _PAUSE).exists() and classifier_currency.read(_helper())[0] is not None:
        (records / _PAUSE).unlink(missing_ok=True)


def land_ci_green(repo, pr, head, *, checkout, records, reviews, required, dry_run=False,
                  request=None, run=subprocess.run, environ=None):
    """The deterministic ci-green lane: classify, dry merge, execute; no agent.

    Tier 3 or a dry run that is not ready at the event's head is refused and
    never retried; an execute without a verified merge is read back and
    recorded, never retried. Infrastructure faults (no checkout, a failed
    fetch or classify) raise plain Refused and stay pending. An operator hold
    raises MergeHeld at any step before the execute, and settles nothing. So
    does a classifier that is not proved current, before it is asked and again
    before the execute.
    `reviews(repo, pr, head)` is review_gate.objection with its readers bound. It
    is asked first and again after the dry run, since classify can take minutes.
    `required(info, git)` is required_review.state, bound the same way and asked at
    the same two points: no objection is not the same as a review.
    """
    author = landing_author(environ)
    request = request or api({'forge': 'forgejo'}, None)
    info = _preflight(repo, pr, head, request)
    refuse_rejected(repo, pr, head, reviews)
    if dry_run:
        # The list of protected paths needs a fetch, and a preview writes nothing.
        refuse_unreviewed(info, required)
        return 'dry-run', (f'would classify and land forge {repo}#{pr}@{head} through pr-risk, '
                           'unless it changes a protected path without a review')
    checkout = _checkout(repo, checkout, request, info, run)
    git = _git(checkout, run)
    refuse_unreviewed(info, required, git)
    record = Path(records) / f'{repo.replace("/", "__")}-{pr}-{head}.json'
    record.parent.mkdir(parents=True, exist_ok=True)
    # A tier from an old classifier is no tier. Not a refusal either: that would
    # expire the landing while the host waits for its refresh.
    _check_currency(record.parent)
    helper = [sys.executable, str(_helper())]
    classified = run([*helper, 'classify', '--forge', 'forgejo', '--repo', repo, '--pr', str(pr),
                      '--checkout', str(checkout), '--output', str(record), '--author', author],
                     capture_output=True, text=True, timeout=900)
    verdict = _last_json(classified.stdout) if not classified.returncode else None
    if verdict is None:
        raise eph.Refused(f'pr-risk classify failed: {_why(classified)}')
    tier = verdict.get('tier')
    if type(tier) is not int or tier >= 3:
        raise LandingSettled(LANDING_REFUSED, f'tier {tier} (record {verdict.get("id")}) needs an '
                             'independent review; no automatic landing, no retry')
    merge = [*helper, 'merge', str(record), '--checkout', str(checkout), '--diff-bound',
             '--author', author, '--expected-head', head]
    refuse_held(repo)
    dry = run(merge, capture_output=True, text=True, timeout=300)
    # Before the dry run is judged: a refusal made under a hold or by an old
    # classifier must not settle the event. Only local code runs after it.
    _last_look(repo, pr, head, info, git, checkout=checkout, records=records, reviews=reviews,
               required=required, request=request, run=run)
    ready = _last_json(dry.stdout) if not dry.returncode else None
    if not ready or ready.get('ready') is not True or ready.get('head') != head or ready.get('executed'):
        why = _why(dry) if dry.returncode else f'dry run said {json.dumps(ready)[:160]}'
        raise LandingSettled(LANDING_REFUSED, f'tier {tier} not ready at {head}: {why}; no retry')
    try:
        done = run([*merge, '--execute'], capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return _read_back(repo, pr, head, request, 'execute reply lost (timeout)')
    if done.returncode:
        return _read_back(repo, pr, head, request, f'execute refused: {_why(done)}',
                          refused=_http_405(done))
    if (_last_json(done.stdout) or {}).get('executed') is not True:
        return _read_back(repo, pr, head, request, 'execute reply unreadable')
    state, receipt = _read_back(repo, pr, head, request, f'tier {tier} executed')
    return state, receipt + '; exact-main CI remains a handoff'
