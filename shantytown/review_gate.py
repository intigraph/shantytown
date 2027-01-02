"""Whether a recorded review result stops the automatic landing of one head.

A review job could not post its REQUEST CHANGES on the pull request. The only
record was its result on the tracker, the landing read only the forge, and it
merged the rejected head twenty minutes later. So the landing also reads what
st wrote on the tracker, which reviews still run on any declared host, and
which rejections never reached the tracker.

This only ever stops a landing. An APPROVE here lifts an earlier rejection of
the same head; it is not proof of an independent review and grants nothing.
"""
from __future__ import annotations

import re

from . import ephemeral, job_names, job_profiles

BLOCKING = ('request-changes', 'blocked')
# The first line of ephemeral.report_head, which st builds from its own ledger.
_RESULT = re.compile(r'\[ephemeral review (\S+?)#(\d+)\] (\S+) \([^()\n]*\): ([A-Z-]+)')
# The end of that line (ephemeral.review_origin). An older st did not write it.
_ASKED = re.compile(r'; review asked for: (yes|no)')
_SHA = re.compile(r' SHA: ([0-9a-f]{40})\.')


def result_prefix(repo, pr):
    return f'[ephemeral review {repo}#{pr}] '


def result(repo, pr, evidence, author, text, comments, at=None):
    """One evidence item and its parent's comments as {job, evidence, verdict, head, at, asked}.

    `head` is None when no st receipt names this evidence: the item and the
    receipt are two writes, and the second one can be lost. `author` is None on
    a tracker that records none. `at` is when the evidence was written, or None.
    `asked` is whether somebody asked for this review, None when it does not say."""
    match = _RESULT.match(text)
    if not match or (match[1], match[2]) != (repo, str(pr)):
        raise ValueError(f'review evidence {evidence} is unreadable')
    job, verdict = match[3], match[4].lower()
    if verdict not in job_profiles.VERDICTS:
        raise ValueError(f'review evidence {evidence} has an unknown verdict')
    if verdict == 'approve' and (not re.fullmatch(job_names.ANY, job) or author not in (None, job)):
        # Only the job's own approval may lift a rejection.
        verdict = 'failed'
    heads = {found[1] for body in comments
             if body.startswith('Ephemeral review: ') and body.endswith(f' Evidence: {evidence}.')
             and (found := _SHA.search(body))}
    if len(heads) > 1:
        raise ValueError(f'review evidence {evidence} names two heads')
    origin = _ASKED.findall(text.split('\n', 1)[0])
    return dict(job=job, evidence=evidence, verdict=verdict, head=next(iter(heads), None), at=at,
                asked=origin[0] == 'yes' if len(origin) == 1 else None)


def recorded(tracker, repo, pr, approving=None):
    """Every review result of this pull request, oldest first; raises when unread.

    `approving` is the APPROVE of a job that is landing it now, in the same form.
    The job's result is written after that landing, so the tracker does not have it
    yet. It takes its place by time: a result that came later, or one of unknown
    age, stays newer. The job's own recorded result replaces it."""
    from . import files
    if isinstance(tracker, files.FilesTracker):
        answer = files.review_results(tracker, repo, pr)
    else:
        read = getattr(tracker, 'review_results', None)
        answer = read(repo, pr) if read else None
    if answer is None:
        raise ValueError('this tracker cannot list review results')
    rows = answer.exact()
    if approving is None or any(row['job'] == approving['job'] for row in rows):
        return rows
    older = [row for row in rows if row['at'] and row['at'] <= approving['at']]
    return [*older, approving, *(row for row in rows if row not in older)]


def running(root, peers, repo, pr, forge):
    """(rows, unknown): the review_rows of this pull request on every declared
    host, and this host when its own cannot be read.

    A peer shows its last readable census, however old, and nothing when it has
    none. A laptop that was off for 15 minutes held every landing here, with no
    review of any of those heads. What an old census cannot show is a review
    that started on that peer later."""
    from . import peer_items
    rows, _unread = peer_items.cached_reviews(root, peers, max_age=float('inf'))
    local = peer_items.review_rows(root)
    unknown = ['this host (job ledger unreadable)'] if local is None else []
    rows = [*(('this host', row) for row in local or ()), *rows]
    return ([(host, row) for host, row in rows
             if (row['forge'], row['repo'], str(row['pr'])) == (forge, repo, str(pr))], unknown)


def over(rec, *, api, tracker):
    """Why this rejection can hold no landing any more, or '' while it still can.

    Only a merge or a newer APPROVE of exactly that head is final. A closed pull
    request can be reopened and a head can be moved back: a rejection archived
    in between was gone for this host and its peers, and the rejected head landed.

    `rec` is a finished review that ephemeral.unposted_rejection names. Raises
    when a fact is unread or odd: UNKNOWN never counts as merged or approved.
    `tracker()` is called only when the pull request is not merged."""
    repo, pr, head = rec['repo'], int(rec['pr']), ephemeral.reported_review_head(rec)
    info = api(f'repos/{repo}/pulls/{pr}')
    state, merged = info['state'], info['merged']
    if (info['number'] != pr or info['base']['repo']['full_name'] != repo or type(merged) is not bool
            or (state, merged) not in (('open', False), ('closed', False), ('closed', True))):
        raise ValueError(f'pull request {repo}#{pr} is unreadable')
    if merged:
        return 'merged'
    if not (isinstance(head, str) and re.fullmatch(r'[0-9a-f]{40}', head)):
        raise ValueError(f'head of the review of {repo}#{pr} is unreadable')
    # The same comparison as in objection: one of unknown age lifts nothing.
    ended = float(rec['result']['at'])
    if any(row['verdict'] == 'approve' and row['head'] == head and row['at'] and row['at'] > ended
           for row in recorded(tracker(), repo, pr)):
        return 'approved later'
    return ''


def objection(repo, pr, head, *, root, tracker, peers, forge, approving=None):
    """('', False) when nothing recorded stops this head, else (why, unknown).

    `approving` is as in `recorded`."""
    try:
        # Jobs first: one that ends between the two reads then shows its result.
        jobs, unknown = running(root, peers, repo, pr, forge)
        results = recorded(tracker, repo, pr, approving)
    except Exception as error:  # noqa: BLE001 - an unread record is UNKNOWN, never "no review"
        return f'review results of {repo}#{pr} UNKNOWN ({type(error).__name__}: {str(error)[:160]})', True
    newest = unbound = None
    for row in results:
        if row['verdict'] not in (*BLOCKING, 'approve'):
            continue                       # the job ended without an opinion
        if row['head'] == head:
            newest, unbound = row, None
        elif row['head'] is None and row['verdict'] in BLOCKING:
            unbound = row
    if newest and newest['verdict'] in BLOCKING:
        return (f"review {newest['job']} ended {newest['verdict'].upper()} at this head "
                f"(evidence {newest['evidence']}); a later APPROVE of the same head lifts it"), False
    if unbound:
        return (f"review {unbound['job']} ended {unbound['verdict'].upper()} at an UNKNOWN head "
                f"(evidence {unbound['evidence']})"), True
    # A saved census can still list a job whose result is already recorded.
    ended = {row['job'] for row in results}
    jobs = [(host, row) for host, row in jobs if row['name'] not in ended and row['head'] in (None, head)]
    # Here `newest` is an APPROVE or nothing. One of unknown age lifts nothing.
    lifted_to = (newest and newest['at']) or 0
    for host, row in jobs:
        if 'verdict' in row and row['ended_at'] >= lifted_to:
            return (f"review {row['name']} on {host} ended {row['verdict'].upper()} at "
                    f"{'this' if row['head'] else 'an UNKNOWN'} head, and its result is not proved on the "
                    "tracker; a later APPROVE of this head lifts it"), False
    waiting = [f"{row['name']} on {host} ({row['state']})" for host, row in jobs if 'verdict' not in row]
    if waiting:
        return f"review of this head not finished: {', '.join(waiting)}", False
    if unknown:
        return f"running reviews UNKNOWN on {', '.join(unknown)}", True
    return '', False
