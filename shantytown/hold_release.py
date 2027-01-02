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
So nothing here says so, and nothing here guesses. st writes a notice on the pull
request before it removes its own review label (hold_comment.announce). That notice
opens a window on the forge's own clock, and a removal inside any window releases
nothing, whoever did it and whichever labelling it ended.

`standing` asks about the label itself, with or without a hold in a job's record. st
looked at its label a last time, a person took it off and set it again, and the
removal by st then ended the new one: no record and no notice named that hold, and
the head landed. So a removal in a window that ended anything else than the very
event which each notice names may have used up somebody's hold, and that hold stands.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math
import time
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
    #: It ends by itself, so nobody has to act and no label has to come back.
    waits: bool = False
    #: Somebody's own label was perhaps used up, so st has no claim on a new one.
    used: bool = False


class Unseen(Exception):
    """The label history or its notices prove nothing. `person`: reading again changes nothing."""
    person = False


class Seen(NamedTuple):
    """The label history and the removal notices of one pull request, read at `now`."""
    changes: list
    moves: list
    notices: list
    now: float

    def covered(self, at):
        return [notice for notice in self.notices if notice.covers(at)]

    def when(self):
        """From what time on a removal counts again, as the end of a sentence, or ''."""
        end = max((notice.end for notice in self.notices), default=None)
        return '' if end is None else f'; a removal counts only after {_utc(end)}'


def _utc(at):
    return datetime.fromtimestamp(math.ceil(at), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def look(api, ev):
    """Read a Seen, or raise Unseen. One without a hold label costs no read of the comments."""
    repo, pr, forge = ev['repo'], ev['pr'], ev.get('forge') or 'github'
    # Before the history. A window that ends between the two would look closed, and
    # the removal that arrived in its last second would not be in the history.
    now, what, notices = time.time(), 'the label history', []
    try:
        changes, moves = hold_comment.release_history(api(), repo, pr, forge)
        if any(not added and (i == 0 or not changes[i - 1][2]) for i, (_, _, added) in enumerate(changes)):
            raise hold_comment.Ambiguous('a removed label that was not set before')
        if changes:
            what = 'the list of removal notices'
            notices = hold_comment.notices(api(), repo, pr, forge)
    except hold_comment.Ambiguous as error:
        unseen = Unseen(f'{what} is ambiguous ({error})')
        unseen.person = True
        raise unseen from error
    except Exception as error:  # noqa: BLE001 - an unread history is UNKNOWN, never a release
        raise Unseen(f'{what} could not be read ({type(error).__name__}: {str(error)[:120]})') from error
    return Seen(changes, moves, notices, now)


def _used_up(seen):
    """When a removal perhaps ended somebody's hold that nobody released since, or None."""
    used, ended = None, set()
    for event, at, added in seen.changes:
        if added:
            ended.add(event)
            continue
        covering = seen.covered(at)
        if not covering:
            used = None                                       # a real release, of everything before it
        elif any(ended != {notice.event} for notice in covering):
            used = at
        ended = set()
    return used


def standing(read, info, *, removing=False):
    """What the hold label itself says against this landing, as Open, or None.

    Asked for every landing, also when no job recorded a hold. `removing`: st asks
    before or after it removes its own label, so that label and the window of its
    notice say nothing yet."""
    try:
        seen = read()
    except Unseen as error:
        return Open('a possible hold label', str(error), landing_disposition.BY_ADMINISTRATOR if error.person
                    else 'repair that read', True, error.person)
    if at := _used_up(seen):
        return Open('a hold label that was set again', f'it was removed at {_utc(at)}, when st had '
                    'announced the removal of another one',
                    (UNHOLD if pr_hold.labelled(info) else RELEASE) + seen.when(), False, True, used=True)
    changes, now = seen.changes, seen.now
    if removing:
        # st would use up its own label: every open notice has to name what it ends.
        ends = [notice.end for notice in seen.notices
                if changes[-1][2] and now <= notice.end and notice.event != changes[-1][0]]
        return Open('the hold label', 'the removal that was announced for another labelling may still arrive',
                    f'approve again after {_utc(max(ends))}', False, False, waits=True) if ends else None
    if pr_hold.labelled(info):
        return Open('the hold label', 'it is on the pull request', UNHOLD + seen.when(), False, False)
    if changes and changes[-1][2]:
        return Open('the hold label', 'the newest event in the label history sets it, and the pull request '
                    'does not show it', 'wait for the next pass, which reads both again', True, False, waits=True)
    if ends := [notice.end for notice in seen.notices
                if now <= notice.end and notice.attempt not in hold_comment.RETURNED]:
        return Open('the hold label', 'a removal by st was announced and may still arrive until '
                    f'{_utc(max(ends))}', 'wait for the next pass after that time', False, False, waits=True)
    return None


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


def _event(head, newest, labels, seen):
    """What is missing for a release event of this head, or ''."""
    changes = labels.changes
    if not changes:
        return 'the label history shows no hold'
    if changes[-1][2]:
        return 'the newest event in the label history sets the hold'
    if changes[-1][1] <= newest:
        return 'the label was removed before the newest recorded hold'
    if labels.covered(changes[-1][1]):
        return 'the label was removed in the time of a removal notice, and such a removal releases no hold'
    if not _placed(head, changes[-1], seen, labels.moves):
        return 'it is not proved that this head was current when the label was removed'
    return ''


def unreleased(ev, info, holds, *, asked, seen, read, comments, tracker, role_of):
    """None when every hold is released for this head, else Open.

    `asked`: a standing APPROVE of this head by a review that somebody asked for.
    `seen`: when records show this head on the pull request. `read()` gives the label
    history as `look` does. `comments(item)` gives the complete comments of a work item,
    as (text, row), oldest first. `tracker()` and `role_of` prove whose signature a disposition carries."""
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
    when, used = '', False
    try:
        labels = read()
        when, used = labels.when(), _used_up(labels) is not None
        if why := _event(head, newest, labels, seen):
            missing.append(why)
        newest = max([newest, *(at for _, at, added in labels.changes if added)])
    except Unseen as error:
        missing.append(str(error))
        unknown, person = True, person and error.person
    release = bool(missing)
    for item in dict.fromkeys(hold.item for hold in left if hold.kind == DECISION):
        if lacks := landing_disposition.missing(ev, item, lambda item=item: comments(item), newest,
                                                tracker=tracker, role_of=role_of):
            missing.append(lacks.why)
            steps.append(lacks.action)
            unknown, person = unknown or lacks.unknown, person and lacks.person
    # No release event helps where only the administrator can go on.
    if release and landing_disposition.BY_ADMINISTRATOR not in steps:
        steps.insert(0, (UNHOLD if pr_hold.labelled(info) else RELEASE) + when)
    if not missing:
        return None
    return Open(' and '.join(dict.fromkeys(map(str, left))), '; '.join(missing), ', then '.join(dict.fromkeys(steps)),
                unknown, person, used=used)
