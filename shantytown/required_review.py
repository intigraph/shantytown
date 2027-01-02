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

A reviewed head is not a released one. Whether the holds in the records of this
pull request have ended is asked separately (hold_release), review or not. So is
what the label itself says, also when no record shows a hold.
"""
from __future__ import annotations

import functools
import json
import re

from . import hold_release, pr_events, pr_hold, review_gate
from .precompact import CHECKPOINT_MARKER

REQUIRED, HELD, UNKNOWN = 'required', 'held', 'unknown'

#: Words that make a landing wait although they ask for no label. Narrow on
#: purpose: "needs review" stands in half of all items and orders nothing.
_REVIEW = re.compile(r'\b(?:only\s+after|not\s+(?:be\s+)?merged?\s+(?:before|without|until))\s+'
                     r'(?:an?\s+|the\s+)?independent\s+review\b', re.IGNORECASE)


class Unread(Exception):
    """A fact that decides whether a review is required could not be read."""


class Why(str):
    """`person`: this landing goes on only after somebody acts, so a decision item names it.
    `waits` and `used` are those of hold_release.Open."""
    person = waits = used = False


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


def asked_for(rows, head, writer):
    """Whether a standing APPROVE in these rows comes from a review that somebody asked for."""
    found = False
    for row in rows:
        if row['verdict'] in review_gate.BLOCKING and row['head'] in (None, head):
            found = False
        elif row['verdict'] == 'approve' and row['head'] == head and row['job'] != writer:
            found = found or row.get('asked') is True
    return found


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


def _shared(writer, text):
    """(hold kinds, publication lines) of this job's shared result; Unread when it
    does not say, or when its lines are broken, doubled or contradict each other."""
    head = _RUN.match(text)
    if not head or head[2] != writer:
        raise Unread('broken headline')
    _, said, value = head[1].partition(_LAUNCH_HOLD)
    launch = re.fullmatch(r'no|(yes)(?:, kind (\S+))?', value)
    if said and not launch:
        raise Unread('broken launch hold')
    launched, kind = (bool(launch[1]), launch[2]) if said else (False, None)
    if kind and not hold_release.stated_kind(dict(kind=kind)):
        raise Unread('unknown kind of the launch hold')
    lines = [_line(text, label) for label in ('Publication', 'End publication')]
    answers = {bool({'manual', 'decision'} & set(row['hold_policy']['sources']))
               for row in lines if 'hold_policy' in row}
    answers |= {launched} if said else set()
    if len(answers) > 1 or len({row['pr'] for row in lines if row.get('pr') is not None}) > 1:
        raise Unread('its lines contradict each other')
    kinds = hold_release.kinds(launched, kind, lines)
    # A result without a launch hold is from an older st. Its "Publication:" line
    # can be the job's own words. Nearly every ending of a task appends an "End
    # publication:" line, so a second one shows there as doubled.
    if not kinds and not said and 'hold_policy' not in lines[1]:
        raise Unread(_SILENT)
    return kinds, lines


def _shows(ev, publications):
    """Whether one of these publications put the head of `ev` on its pull request."""
    return any(row.get('head') == ev['head'] and row.get('pr') == ev['pr']
               and (row.get('verified') is True or row.get('state') == 'published') for row in publications)


def _recorded_at(rec):
    at = (rec.get('result') or {}).get('at') or rec.get('ended_at')
    return float(at) if type(at) in (int, float) else None


def _launch(ev, branch, records, rows):
    """(holds, items, seen) from the job records of this host and the shared results.

    A shared result that does not answer is a silent hold, and so is a branch of a
    job that neither place has. `seen` is when records show this head published."""
    writer, found, holds, items, seen = pr_events.job_of_branch(branch), False, [], [], []
    answered = False
    for rec in records:
        name, item, at = rec['name'], rec.get('item'), _recorded_at(rec)
        found = found or name == writer
        answered = answered or name == writer and rec.get('pr') == ev['pr']
        items.append(item)
        publications = [rec.get('publication') or {}, rec.get('end_publication') or {}]
        stated = hold_release.stated_kind(rec.get('hold_details')) or (
            hold_release.DECISION if rec.get('hold_source') == 'decision' else None)
        holds += [hold_release.Hold(name, kind, at, item, coming=not rec.get('result') and at is None)
                  for kind in hold_release.kinds(pr_hold.wanted(rec), stated, publications)]
        if at is not None and _shows(ev, publications):
            seen.append(at)
    for row in rows:
        # A haul member's result has the same title and author. It starts with the
        # job's name, holds only the job's own words and answers nothing.
        if row['kind'] != 'run' or row['author'] != writer or row['text'].startswith(f'{writer} '):
            continue
        bound, at, item = pr_events._binds(ev, branch, row), row.get('at'), row['item']
        try:
            kinds, lines = _shared(writer, row['text'])
        except Unread as error:
            # The full record on this host says what an old result left out.
            if str(error) != _SILENT or bound and not answered:
                holds.append(hold_release.Hold(writer, None, at, item,
                                               silent=f'shared result of job {writer}: {error}'))
            kinds, lines = (), ()
        if bound:
            found = True
            items.append(item)
            holds += [hold_release.Hold(writer, kind, at, item) for kind in kinds]
            if at is not None and _shows(ev, lines):
                seen.append(at)
    if writer and not found:
        holds.append(hold_release.Hold(
            writer, None, None, coming=True,
            silent=f'no record of job {writer}, whose branch this is, on this host or on the tracker'))
    return holds, [item for item in items if item], seen


def _read_item(tracker, item):
    """(the work item, its raw row, the complete comments as (text, row), oldest first)."""
    from .job_context import complete_comments
    from .work_item import _comment_body, _comments, exact
    show = getattr(tracker, 'show_with_comments', None)
    found, raw = show(item) if callable(show) else (exact(tracker, item), {})
    if found.id != item:
        raise Unread(f'the tracker answered another item than {item}')
    rows = complete_comments(raw)
    comments = [(_comment_body(row), row) for row in (_comments(tracker, item) if rows is None else rows)]
    if any(body is None for body, _ in comments):
        raise Unread(f'a comment on {item} is unreadable')
    if all(type(row.get('id')) is int for _, row in comments):
        comments.sort(key=lambda comment: comment[1]['id'])
    return found, raw, comments


def _item(tracker, item):
    """Why the work item or a comment on it asks for a review, or ''."""
    from .job_context import acceptance_field
    found, raw, rows = _read_item(tracker, item)
    # A checkpoint quotes a whole session, other pull requests included.
    comments = [body for body, _ in rows if not body.startswith(CHECKPOINT_MARKER)]
    for text in (found.title, found.description, acceptance_field(raw), *comments):
        if isinstance(text, str) and (match := pr_hold.asks(text) or _REVIEW.search(text)):
            return f'{item} says "{" ".join(match[0].split())}"'
    return ''


def state(ev, info, *, git, mode, records, tracker, api, role_of, approving=None, release_only=False,
          removing=False):
    """('', '') when this head may land, else (REQUIRED, HELD or UNKNOWN, why).

    Three questions, for every landing on either forge: is this head reviewed, are the
    holds in its records released, and does the hold label itself still stand for
    somebody? An answer to one never answers another.

    `info` is the forge's pull request, `git` runs git in a checkout that has
    its base and head (None leaves the protected paths out, for a preview),
    `mode()` says why the repository's policy requires a review, `records()`
    gives this host's task records and `tracker()` the tracker. `api()` is the forge
    client that reads the label history, `role_of(name)` the crew role of the person
    whom a root-owned policy names as the administrator. `approving` is the APPROVE of the review job that is landing this head,
    as in review_gate.recorded. `release_only`: the forge's own gate asks for the
    review (GitHub), and only the other questions are left. `removing`: st asks for the
    removal of its own label, which `info` still shows."""
    repo, pr, branch = ev['repo'], ev['pr'], (info.get('head') or {}).get('ref')
    writer, where = pr_events.job_of_branch(branch), f"{ev['repo']}#{ev['pr']} at {ev['head'][:12]}"
    unread, needed = [], []

    def ask(what, read, default=''):
        try:
            return read()
        except Exception as error:  # noqa: BLE001 - an unread demand is UNKNOWN, never "none"
            unread.append(f'{what} ({_why(error)})')
            return default

    def launch():
        shared = getattr(tracker(), 'pull_request_records', None) if writer else None
        rows = shared(pr_events.pr_address(ev), writer) if shared else None
        return _launch(ev, branch, records(), [] if rows is None else rows.exact())

    holds, items, seen = ask('launch record', launch, (None, [], []))
    read = functools.cache(lambda: hold_release.look(api, ev))

    def result(kind, text, left=None, *, person):
        why = Why(text)
        shown = pr_hold.labelled(info) or info.get('draft') is not False
        why.person = person and not shown
        if left:
            why.waits, why.used = left.waits, left.used
        return kind, why

    def lands():
        # Every way to a landing ends here. A hold label that somebody set again is in
        # no record, so a head without a recorded hold landed on its removal by st.
        left = hold_release.standing(read, info, removing=removing)
        if not left:
            return '', ''
        return result(UNKNOWN if left.unknown else HELD, f'{where}: {left.holds} is not released: {left.missing}. '
                      f'To release it, {left.action}', left, person=left.person)

    if release_only and not unread and not holds:
        return lands()
    rows, note = [], ''
    try:
        rows = review_gate.recorded(tracker(), repo, pr, approving)
        proven, note = approval(rows, ev['head'], writer)
    except Exception as error:  # noqa: BLE001 - an unread review is not a missing one
        proven, note = None, f'recorded reviews ({_why(error)})'
    reviewed = release_only or proven

    def open_holds(asked):
        return holds and hold_release.unreleased(
            ev, info, holds, asked=asked, read=read, role_of=role_of, tracker=tracker,
            seen=[*seen, *(row['at'] for row in rows if row['head'] == ev['head'] and row['at'])],
            comments=lambda item: _read_item(tracker(), item)[2])

    if reviewed:
        if unread:
            return result(UNKNOWN, f'{where}: whether a hold still stands is UNKNOWN; could not read '
                          f"{', '.join(unread)}. Repair that read", person=False)
        left = open_holds(asked_for(rows, ev['head'], writer))
        if not left:
            return lands()
        if proven is None:
            # An APPROVE that could not be read may be all that a review hold waits for.
            return result(UNKNOWN, f'{where}: {left.holds} is not released: {left.missing}; could not read '
                          f'{note}. Repair that read, or {left.action}', person=False)
        return result(UNKNOWN if left.unknown else HELD,
                      f'{where}: {left.holds} is not released: {left.missing}. To release it, {left.action}',
                      left, person=left.person and (proven or not any(hold.coming for hold in holds)))

    needed.append(ask('repository review policy', mode))
    if git:
        needed.append(ask('protected paths', lambda: _paths(git, info)))
    needed += dict.fromkeys(f'job {hold.job} was launched or published with a hold'
                            for hold in holds or () if not hold.silent)
    for item in dict.fromkeys([ev.get('item'), *items]):
        if item:
            needed.append(ask(f'work item {item}', lambda item=item: _item(tracker(), item)))
    needed = '; '.join(why for why in needed if why)
    silent = [] if needed else [f'launch record ({hold.silent})' for hold in holds or () if hold.silent]
    if not needed and not unread and not silent:
        return lands()
    # What the review alone would leave open. The one that is asked for now counts.
    left = open_holds(True)
    after = f' The review does not release {left.holds}: {left.missing}. After it, {left.action}' if left else ''
    if needed and proven is False:
        return result(REQUIRED, f'{where}: independent review required: {needed}; {note}.{after}', person=False)
    person = proven is False and not unread and not any(hold.coming for hold in holds) and (
        not left or left.person)
    unread += silent
    # Without the recorded reviews an APPROVE may exist: start no second review.
    if proven is None:
        unread.insert(0, note)
    return result(UNKNOWN, (f'{where}: ' + (
        f'independent review required: {needed}; ' if needed else 'whether this head needs a review is UNKNOWN; ')
        + f"could not read {', '.join(unread)}. Repair that read, "
        'or let a review job APPROVE exactly this head.' + after), person=person)
