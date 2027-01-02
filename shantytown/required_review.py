"""Whether a green head on a forge without its own review gate still needs its first review.

A lead asked in a comment for a draft with the hold label, lifted only after an
independent review. The launch did not read that comment, the pull request
opened ready and without the label, the repository's review policy was `none`
and it listed no protected paths. Every check was green, so the landing merged
a head that nobody had reviewed. No veto was missing: there was no review yet,
and nothing asked whether there had to be one.

So the landing asks here. Only the APPROVE that a review job recorded for
exactly this head proves a review. Without one, each place that can demand a
review is read again. The label and the draft state are not among them: they are
what got lost. A place that cannot be read is UNKNOWN, never "not required".
"""
from __future__ import annotations

import json
import re

from . import pr_events, pr_hold, review_gate
from .precompact import CHECKPOINT_MARKER

REQUIRED, UNKNOWN = 'required', 'unknown'

#: Words that make a landing wait although they ask for no label. Narrow on
#: purpose: "needs review" stands in half of all items and orders nothing.
_REVIEW = re.compile(r'\b(?:only\s+after|not\s+(?:be\s+)?merged?\s+(?:before|without|until))\s+'
                     r'(?:an?\s+|the\s+)?independent\s+review\b', re.IGNORECASE)


class Unread(Exception):
    """A fact that decides whether a review is required could not be read."""


def _why(error):
    text = ' '.join(str(error).split())[:160]
    return text if isinstance(error, Unread) else f'{type(error).__name__}: {text}'


def approval(rows, head, writer):
    """(proven, note) from review_gate's rows, oldest first.

    The newest opinion on this head must be an APPROVE of a job that did not
    write the head. The note says what was found instead."""
    proven, note = False, 'no review of this head is recorded'
    for row in rows:
        verdict, job = row['verdict'], row['job']
        if verdict in review_gate.BLOCKING and row['head'] in (None, head):
            proven, note = False, f'review {job} ended {verdict.upper()}'
        elif verdict != 'approve':
            continue
        elif row['head'] == head and job != writer:
            proven, note = True, ''
        elif not proven and row['head'] == head:
            note = f'{job} approved its own change'
        elif not proven:
            note = f"the APPROVE of {job} is for {'head ' + row['head'][:12] if row['head'] else 'an UNKNOWN head'}"
    return proven, note


def _paths(git, info):
    """Why the base branch's own list protects a changed file, or ''."""
    base, head = (info.get('base') or {}).get('sha'), info['head']['sha']
    if not re.fullmatch(r'[0-9a-f]{40}', base or ''):
        raise Unread('the forge gave no base commit')
    # Not FETCH_HEAD: other programs fetch into this checkout at the same time.
    names = git('diff', '--no-renames', '--name-only', '-z', f'{base}...{head}')
    why = pr_hold.path_reason(git, base, [name for name in names.split('\0') if name])
    if why.startswith(pr_hold.LIST):
        # A list that could not be used. For a new pull request that is a reason
        # to hold; here it is a read to repair, and no review is started for it.
        raise Unread(why)
    return why


def _held(name, *publications, hold=False):
    """Why a job's record demands a review, or ''. The record keeps the demand
    when the label or the draft state never reached the pull request."""
    if hold or any(row.get('hold') or (row.get('hold_policy') or {}).get('sources') for row in publications):
        return f'job {name} was launched or published with a hold'
    return ''


#: The headline of ephemeral.report_text, alone on its line and written by st.
_RUN = re.compile(r'(?:Investigate alert episode [^\n]*\n)?(\[ephemeral [^\n]*?\] (\S+) \([^()\n]*\): [^\n]*)')
_LAUNCH_HOLD = '; launch hold: '
_SILENT = 'it does not say whether the launch had a hold'


def _line(text, label):
    """The one object st appended under this label, or {} without such a line."""
    found = text.split(f'\n\n{label}: ')[1:]
    if not found:
        return {}
    try:
        value = json.loads(found[0].split('\n', 1)[0])
    except ValueError:
        value = None
    if len(found) > 1 or not isinstance(value, dict):
        raise Unread(f'{"doubled" if len(found) > 1 else "broken"} "{label}:" line')
    policy = value.get('hold_policy', {'sources': []})
    sources = policy.get('sources') if isinstance(policy, dict) else None
    if (not isinstance(value.get('hold', {}), dict) or not isinstance(sources, list)
            or any(not isinstance(source, str) for source in sources)):
        raise Unread(f'broken hold in the "{label}:" line')
    return value


def _shared_hold(writer, text):
    """Why the shared result of this job demands a review, or ''; Unread when it
    does not say, or when its lines are broken, doubled or contradict each other."""
    head = _RUN.match(text)
    if not head or head[2] != writer:
        raise Unread('broken headline')
    _, said, value = head[1].partition(_LAUNCH_HOLD)
    if said and value not in ('yes', 'no'):
        raise Unread('broken launch hold')
    lines = [_line(text, label) for label in ('Publication', 'End publication')]
    answers = {bool({'manual', 'decision'} & set(row['hold_policy']['sources']))
               for row in lines if 'hold_policy' in row}
    answers |= {value == 'yes'} if said else set()
    if len(answers) > 1 or len({row['pr'] for row in lines if row.get('pr') is not None}) > 1:
        raise Unread('its lines contradict each other')
    reason = _held(writer, *lines, hold=value == 'yes')
    # A result without a launch hold is from an older st. Its "Publication:" line
    # can be the job's own words. Nearly every ending of a task appends an "End
    # publication:" line, so a second one shows there as doubled.
    if not reason and not said and 'hold_policy' not in lines[1]:
        raise Unread(_SILENT)
    return reason


def _launch(ev, branch, records, rows):
    """(reason, items, unread) from the job records of this host and the shared results.

    `unread` says why the launch is UNKNOWN: a shared result that does not answer,
    or a branch of a job that neither place has. It hides no demand and no item."""
    writer, found, reason, items, unread = pr_events.job_of_branch(branch), False, '', [], ''
    for rec in records:
        found = found or rec.get('name') == writer
        items.append(rec.get('item'))
        reason = reason or _held(rec['name'], rec.get('publication') or {}, rec.get('end_publication') or {},
                                 hold=pr_hold.wanted(rec))
    for row in rows:
        # A haul member's result has the same title and author. It starts with the
        # job's name, holds only the job's own words and answers nothing.
        if row['kind'] != 'run' or row['author'] != writer or row['text'].startswith(f'{writer} '):
            continue
        bound = pr_events._binds(ev, branch, row)
        try:
            demand = _shared_hold(writer, row['text'])
        except Unread as error:
            if bound or str(error) != _SILENT:
                unread = unread or f'shared result of job {writer}: {error}'
            demand = ''
        if bound:
            found = True
            items.append(row['item'])
            reason = reason or demand
    if writer and not found:
        unread = unread or f'no record of job {writer}, whose branch this is, on this host or on the tracker'
    return reason, [item for item in items if item], '' if reason else unread


def _item(tracker, item):
    """Why the work item or a comment on it asks for a review, or ''."""
    from .job_context import acceptance_field, complete_comments
    from .work_item import _comment_body, _comments, exact
    show = getattr(tracker, 'show_with_comments', None)
    found, raw = show(item) if callable(show) else (exact(tracker, item), {})
    if found.id != item:
        raise Unread(f'the tracker answered another item than {item}')
    rows = complete_comments(raw)
    bodies = [_comment_body(row) for row in (_comments(tracker, item) if rows is None else rows)]
    if None in bodies:
        raise Unread(f'a comment on {item} is unreadable')
    # A checkpoint quotes a whole session, other pull requests included.
    comments = [body for body in bodies if not body.startswith(CHECKPOINT_MARKER)]
    for text in (found.title, found.description, acceptance_field(raw), *comments):
        if isinstance(text, str) and (match := pr_hold.asks(text) or _REVIEW.search(text)):
            return f'{item} says "{" ".join(match[0].split())}"'
    return ''


def state(ev, info, *, git, mode, records, tracker, approving=None):
    """('', '') when this head may land, else (REQUIRED or UNKNOWN, why).

    `info` is the forge's pull request, `git` runs git in a checkout that has
    its base and head (None leaves the protected paths out, for a preview),
    `mode()` says why the repository's policy requires a review, `records()`
    gives this host's task records and `tracker()` the tracker. `approving` is the
    APPROVE of the review job that is landing this head, as in review_gate.recorded."""
    repo, pr, branch = ev['repo'], ev['pr'], (info.get('head') or {}).get('ref')
    writer = pr_events.job_of_branch(branch)
    try:
        proven, note = approval(review_gate.recorded(tracker(), repo, pr, approving),
                                ev['head'], writer)
    except Exception as error:  # noqa: BLE001 - an unread review is not a missing one
        proven, note = None, f'recorded reviews ({_why(error)})'
    if proven:
        return '', ''
    needed, unread = [], []

    def ask(what, read, default=''):
        try:
            return read()
        except Exception as error:  # noqa: BLE001 - an unread demand is UNKNOWN, never "none"
            unread.append(f'{what} ({_why(error)})')
            return default

    def launch():
        shared = getattr(tracker(), 'pull_request_records', None)
        rows = shared(pr_events.pr_address(ev), writer) if shared else None
        return _launch(ev, branch, records(), [] if rows is None else rows.exact())

    needed.append(ask('repository review policy', mode))
    if git:
        needed.append(ask('protected paths', lambda: _paths(git, info)))
    reason, items, silent = ask('launch record', launch, ('', [], ''))
    needed.append(reason)
    if silent:
        unread.append(f'launch record ({silent})')
    for item in dict.fromkeys([ev.get('item'), *items]):
        if item:
            needed.append(ask(f'work item {item}', lambda item=item: _item(tracker(), item)))
    needed = '; '.join(why for why in needed if why)
    if not needed and not unread:
        return '', ''
    if needed and proven is False:
        return REQUIRED, f'independent review required: {needed}; {note}'
    # Without the recorded reviews an APPROVE may exist: start no second review.
    if proven is None:
        unread.insert(0, note)
    return UNKNOWN, ((f'independent review required: {needed}; ' if needed else
                      'whether this head needs a review is UNKNOWN; ')
                     + f"could not read {', '.join(unread)}. Repair that read, "
                     'or let a review job APPROVE exactly this head')
