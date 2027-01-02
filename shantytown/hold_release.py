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
proves nothing. A decision needs the administrator's signed disposition as well
(landing_disposition).

With a shared login the history shows that the label was removed, never by whom.
So nothing here says so. For the same reason st writes a notice on the pull request
before it removes its own review label (hold_comment.announce), and a removal with
such a notice is no release. st once relied on asking here first and on setting the
label again afterwards: a hold that came in between was released when st died there.
"""
from __future__ import annotations

from typing import NamedTuple

from . import hold_comment, landing_disposition, pr_hold

REVIEW, DECISION = 'review', 'decision'

RELEASE = 'set the hold label once at this head and remove it again'
UNHOLD = 'remove the hold label at this head once nothing waits for it any more'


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


def unreleased(ev, info, holds, *, asked, seen, api, comments, tracker, role_of):
    """None when every hold is released for this head, else Open.

    `asked`: a standing APPROVE of this head by a review that somebody asked for.
    `seen`: when records show this head on the pull request. `comments(item)` gives
    the complete comments of a work item, as (text, row), oldest first. `tracker()`
    and `role_of` prove whose signature a disposition carries."""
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
            steps.append('wait for its end' if hold.coming else landing_disposition.BY_ADMINISTRATOR)
            unknown, person = True, person and not hold.coming
    what = 'the label history'
    try:
        changes, moves = hold_comment.release_history(api(), repo, pr, ev.get('forge') or 'github')
        newest = max([newest, *(at for _, at, added in changes if added)])
        if why := _event(head, max((hold.at for hold in holds if hold.at is not None), default=0.0),
                         changes, seen, moves):
            missing.append(why)
        else:
            # After the history, never before it or together with it: see announced.
            what = 'the list of removal notices'
            if why := hold_comment.announced(api(), repo, pr, ev.get('forge') or 'github', changes):
                missing.append(why)
    except hold_comment.Ambiguous as error:
        missing.append(f'{what} is ambiguous ({error})')
        unknown = True
    except Exception as error:  # noqa: BLE001 - an unread history is UNKNOWN, never a release
        missing.append(f'{what} could not be read ({type(error).__name__}: {str(error)[:120]})')
        unknown, person = True, False
    release = bool(missing)
    for item in dict.fromkeys(hold.item for hold in left if hold.kind == DECISION):
        if lacks := landing_disposition.missing(ev, item, lambda item=item: comments(item), newest,
                                                tracker=tracker, role_of=role_of):
            missing.append(lacks.why)
            steps.append(lacks.action)
            unknown, person = unknown or lacks.unknown, person and lacks.person
    # No release event helps where only the administrator can go on.
    if release and landing_disposition.BY_ADMINISTRATOR not in steps:
        steps.insert(0, UNHOLD if pr_hold.labelled(info) else RELEASE)
    if not missing:
        return None
    return Open(' and '.join(dict.fromkeys(map(str, left))), '; '.join(missing), ', then '.join(dict.fromkeys(steps)),
                unknown, person)
