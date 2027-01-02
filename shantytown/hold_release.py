"""Whether a hold that a job's record shows was released for one head.

# arming: library -- asked by required_review.state for every landing and arm.

An APPROVE used to answer two questions at once. It proved that somebody had read
the head, and it was also taken as the end of the hold, whoever had asked for the
review and whatever the hold waited for. So a head landed on a review that st had
started by itself, and another one while its decision was still open: in both the
label was lost and only the job's record still showed the hold.

Here stands the second question alone. A hold that waits for a review ends with an
APPROVE that somebody asked for. Every other one needs a release event: the label
was set, and removed after the newest hold, while this very head was current. The
forge's own label history is the only evidence for that; the label being gone now
proves nothing. A decision needs its disposition on the work item as well.

With a shared login the history shows that the label was removed, never by whom.
So nothing here says so, and the same goes for the author of a comment.
"""
from __future__ import annotations

from datetime import datetime
import re
from typing import NamedTuple

from . import ephemeral as eph, hold_comment, pr_hold

REVIEW, DECISION = 'review', 'decision'

#: The first line of a comment on the work item. Only the whole line counts, so a
#: quotation, a checkpoint or a report that contains it is not one.
_DISPOSITION = re.compile(r'Landing disposition: ([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)@([0-9a-f]{40}) '
                          r'(may land|withdrawn)')

RELEASE = 'set the hold label once at this head and remove it again'


class Hold(NamedTuple):
    """One hold of one job. `kind` is None when the record does not state it.

    `silent` says why it is UNKNOWN whether there was a hold at all. `at` is when the
    record was final, or None. `coming`: the record can still arrive or change."""
    job: str
    kind: str | None
    at: float | None
    item: str | None = None
    silent: str = ''
    coming: bool = False

    def __str__(self):
        if self.silent:
            return f'a possible hold of job {self.job} ({self.silent})'
        return f'the hold of job {self.job} ({"kind " + self.kind if self.kind else "its kind is not stated"})'


class Open(NamedTuple):
    """Why holds are not released. `person`: waiting or reading again changes nothing."""
    holds: str
    missing: str
    action: str
    unknown: bool
    person: bool


def stated_kind(details):
    """The kind in a launch's hold details, or None."""
    kind = details.get('kind') if isinstance(details, dict) else None
    return kind if isinstance(kind, str) and kind in hold_comment.KINDS else None


def kinds(launched, kind, publications):
    """What the holds of one job wait for, as a set; None is a kind that is not stated."""
    found = {kind} if launched else set()
    for row in publications:
        policy = row.get('hold_policy') or {}
        sources = policy.get('sources') or []
        if policy.get('release') == pr_hold.INDEPENDENT_REVIEW:
            found.add(REVIEW)
            continue
        for source in sources:
            found.add({'decision': DECISION, 'protected': 'protected path'}.get(source, kind if launched else None))
        if row.get('hold') and not sources and not launched:
            found.add(None)
    return found


def _placed(head, removal, seen, moves):
    """Whether `head` is proved to have been the current one when the label went.

    Some evidence of it must be older than the removal, and no push to another head
    may be newer than that evidence."""
    number, at = removal[:2]
    others = [move for move in moves if move[2] != head]
    return (any(new == head and i < number and not any(other[0] > i for other in others)
                for i, _, new in moves)
            # Forge times are whole seconds, so a push in the same second counts as newer.
            or any(when < at and not any(other[1] >= int(when) for other in others) for when in seen))


def _event(head, newest, changes, seen, moves):
    """What is missing for a release event of this head, or ''."""
    if not changes:
        return 'the label history shows no hold'
    if changes[-1][2]:
        return 'the newest event in the label history sets the hold'
    if len(changes) < 2 or not changes[-2][2]:
        raise hold_comment.Ambiguous('a removed label that was not set before')
    if changes[-1][1] <= newest:
        return 'the label was removed before the newest recorded hold'
    if not _placed(head, changes[-1], seen, moves):
        return 'it is not proved that this head was current when the label was removed'
    return ''


def _time(value):
    at = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if at.tzinfo is None:
        raise ValueError('a time without a zone')
    return at.timestamp()


def _disposition(rows, repo, pr, head, newest, role_of):
    """What is missing for a disposition of this head, or ''. `rows` are (text, row), oldest first."""
    from . import job_names
    missing, other = 'the work item has no disposition for this head', False
    for text, row in rows:
        match = _DISPOSITION.fullmatch(text.split('\n', 1)[0].rstrip())
        if not match:
            continue
        author = row.get('author')
        if (not isinstance(author, str) or re.fullmatch(job_names.ANY, author)
                or role_of(author) not in eph.JOB_MANAGERS):
            continue
        if (match[1], match[2], match[3]) != (repo, str(pr), head):
            other = True
        elif match[4] == 'withdrawn':
            missing = 'the disposition for this head was withdrawn'
        else:
            try:
                late = _time(row.get('created_at')) > newest
            except (AttributeError, ValueError):
                missing = 'the disposition for this head has no usable time'
            else:
                missing = '' if late else 'the disposition for this head is older than the newest hold'
    return missing + ('; there is one for another pull request or head' if missing and other else '')


def unreleased(ev, info, holds, *, asked, seen, api, comments, role_of):
    """None when every hold is released for this head, else Open.

    `asked`: a standing APPROVE of this head by a review that somebody asked for.
    `seen`: when records show this head on the pull request. `comments(item)` gives
    the complete comments of a work item, as (text, row), oldest first."""
    left = [hold for hold in holds if not (asked and hold.kind == REVIEW and not hold.silent)]
    if not left:
        return None
    repo, pr, head = ev['repo'], ev['pr'], ev['head']
    missing, steps, unknown, person = [], [], any(hold.silent for hold in left), True
    newest = max((hold.at for hold in holds if hold.at is not None), default=0.0)
    if pr_hold.labelled(info) or info.get('draft') is not False:
        missing.append('the label or the draft is still there')
    for hold in holds:
        if hold.at is None and not (hold.silent and hold.coming):
            missing.append(f'job {hold.job} has not ended' if hold.coming else
                           f'the record of job {hold.job} has no usable time')
            # No release can be proved to be newer than a record without a time.
            steps.append('wait for its end' if hold.coming else 'decide about the merge by hand')
            unknown, person = True, person and not hold.coming
    try:
        changes, moves = hold_comment.release_history(api(), repo, pr, ev.get('forge') or 'github')
        newest = max([newest, *(at for _, at, added in changes if added)])
        if why := _event(head, max((hold.at for hold in holds if hold.at is not None), default=0.0),
                         changes, seen, moves):
            missing.append(why)
    except hold_comment.Ambiguous as error:
        missing.append(f'the label history is ambiguous ({error})')
        unknown = True
    except Exception as error:  # noqa: BLE001 - an unread history is UNKNOWN, never a release
        missing.append(f'the label history could not be read ({type(error).__name__}: {str(error)[:120]})')
        unknown, person = True, False
    if missing and 'decide about the merge by hand' not in steps:
        steps.append(RELEASE)
    for item in dict.fromkeys(hold.item for hold in left if hold.kind == DECISION):
        try:
            if not item:
                raise LookupError('its record names no work item')
            why = _disposition(comments(item), repo, pr, head, newest, role_of)
        except Exception as error:  # noqa: BLE001 - an unread disposition is none
            why = f'the disposition could not be read ({type(error).__name__}: {str(error)[:120]})'
            unknown, person = True, False
        if why:
            missing.append(why)
            steps.append(f'let a lead or the administrator write a comment on {item or "the work item"} with '
                         f'the first line "Landing disposition: {repo}#{pr}@{head} may land"')
    if not missing:
        return None
    return Open(' and '.join(dict.fromkeys(map(str, left))), '; '.join(missing), ', then '.join(steps),
                unknown, person)
