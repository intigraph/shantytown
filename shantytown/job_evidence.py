"""One durable evidence item and one bounded parent receipt per job run."""
import math
from pathlib import Path
import subprocess
import time

from . import ephemeral

#: The evidence child is one sd create between two exact reads. Under quipu
#: load a single create was measured at 7-35 s, so the tracker's generic 30 s
#: subprocess bound failed two review publications in a row while their
#: siblings landed. The create alone gets this bound; the reads keep theirs.
#: It stays well under the agent harness's default 120 s tool-call limit,
#: since the whole report command (about 40 s besides the create) runs inside
#: one such call. An expired write is still UNKNOWN (it may have landed) and
#: is never retried blindly.
EVIDENCE_WRITE_TIMEOUT_S = 60


class NotWritten(RuntimeError):
    """A board write that was never sent, because a read before it failed or the
    board refused it. It may be tried again; every other failure may have landed.

    The two were stored alike, so a board that was away for a minute lost the
    result of each job that reported in it: nothing ever tried again."""

    def __init__(self, cause):
        super().__init__(str(cause) or type(cause).__name__)
        self.cause = cause


def title(rec):
    """The evidence child's title. The job name in it is what finds a child
    whose creation was never answered."""
    return f"Ephemeral run result: {rec['name']}"


def failure_class(error):
    """A bounded, argv-free cause: TimeoutExpired's text embeds the command,
    which holds the whole report body."""
    if isinstance(error, NotWritten):
        error = error.cause
    if isinstance(error, subprocess.TimeoutExpired):
        return f'TimeoutExpired after {error.timeout:g} s'
    return type(error).__name__


#: Result causes that end a job before its agent ever started. The st
#: controller records these results itself, under the job's name, so the
#: summary must say plainly that the job did no work.
NEVER_RAN = ("launch refused", "launch failed")
NEVER_RAN_NOTE = "{cause} before start; the job never ran; result recorded by the st controller."


AUTHOR_WARNING = 'Authorship NOT recorded, auto-merge will refuse.'


def authorship_failure(rec):
    for field in ('end_publication', 'publication'):
        note = (rec.get(field) or {}).get('authorship')
        if isinstance(note, str) and note.startswith('NOT recorded:'):
            # Forge verification covers the PR, not the workspace's diagnostic.
            if len(note) > len('NOT recorded: ') + 500 or not note.isprintable():
                return 'NOT recorded: invalid receipt diagnostic'
            return note
    return None


def requires_alert_evidence(rec):
    from . import investigate_alert
    return investigate_alert.alert_ticket(rec) or investigate_alert.bound_triage(rec)


def summary(rec, evidence):
    result = rec['result']
    ending = rec.get('end_publication') or {}
    local = ending if ending.get('state') == 'local' else {}
    # A local ending's head was never pushed: it is not the PR's SHA.
    publication = rec.get('publication') or ({'pr': local['pr']} if local else ending)
    checkpoint = ending if ending.get('state') == 'pushed' else ending.get('checkpoint') or {}
    repo = publication.get('repo') or rec.get('repo')
    pr = publication.get('pr') or rec.get('pr')
    head = publication.get('head') or rec.get('head')
    if rec['job'] == 'review':
        # The PR can move after the launch. A receipt that named the launch head
        # would leave the head that was really rejected without a record.
        head = ephemeral.reported_review_head(rec) or head
    parts = [f"Ephemeral {rec['job']}: {result['verdict'].upper()}."]
    held = ending.get("hold") or {}
    if (result.get("verdict") == "done" and held.get("set") is False
            and held.get("draft") is True and held.get("controller") != "queued"):
        parts.append("hold missing, still a draft.")
    if result.get('cause') in NEVER_RAN:
        parts.append(NEVER_RAN_NOTE.format(cause=result['cause'].capitalize()))
    kept = ephemeral.work_kept(rec)
    if kept:
        # Carries its own branch and commit, and says whether they were pushed.
        parts.append(f"Ended by {result['cause']}; {kept}.")
        head = None
    elif repo and pr:
        parts.append(f'PR: {repo}#{pr}.')
    elif checkpoint.get('branch') and checkpoint.get('head'):
        # A failed final push can leave only the earlier verified head recoverable.
        # A --no-pr job's branch is its whole publication, not a checkpoint.
        label = 'Branch only' if checkpoint.get('branch_only') else 'Checkpoint'
        parts.append(f"{label}: {checkpoint['branch']}.")
        head = checkpoint['head']
    if head:
        parts.append(f'SHA: {head}.')
    if local.get('head'):
        parts.append(f"Unpushed work kept locally: {local.get('branch')} at {local['head']}.")
    left = [name for name in ending.get('uncommitted') or () if name in ('AGENTS.md', 'CLAUDE.md')]
    if left:
        # Provisioning's block stays out of the PR; say so, or the dirty
        # workspace reads as stranded work to whoever inspects it.
        parts.append(f"Left uncommitted (st tooling block only): {', '.join(left)}.")
    if authorship_failure(rec):
        parts.append(AUTHOR_WARNING)
    pointer = f" Evidence: {evidence}."
    if len(pointer) > 400:
        raise ValueError('evidence identifier exceeds receipt budget')
    if repo and pr and len(' '.join(parts) + pointer) > 600:
        parts = [f'PR: #{pr}.' if part.startswith('PR: ') else part for part in parts]
    return ' '.join(parts)[:600 - len(pointer)] + pointer


def boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip() or None
    except OSError:
        return None         # not Linux, or hidden: `waited` then takes the safe case


def moment():
    """Now, on the wall clock and as the uptime of this boot.

    The wall clock alone was stored once. One step forward in the wait for an
    unanswered write then ended that wait, and a write that landed late was sent
    a second time."""
    clock = getattr(time, 'CLOCK_BOOTTIME', None)       # goes on while the host sleeps
    up = time.monotonic() if clock is None else time.clock_gettime(clock)
    return {'at': time.time(), 'boot': boot_id(), 'up': up}


def waited(since, now):
    """Seconds that surely passed from one moment to another, or None when `since`
    lacks a clock, as the receipts of older versions do.

    The uptime is exact within one boot. After a restart only the new uptime is
    sure. When the boot is unknown, the difference of the two uptimes is never too
    much either. The wall clock can only make the result smaller; behind `since` it
    was set back and measures nothing, and would hold a result for as long as that."""
    if not all(type(since.get(key)) in (int, float) and math.isfinite(since[key]) for key in ('at', 'up')):
        return None
    up, boots = now['up'] - since['up'], (since.get('boot'), now['boot'])
    if up < 0 or None not in boots and boots[0] != boots[1]:
        up = now['up']
    wall = now['at'] - since['at']
    return min(up, wall) if wall >= 0 else up


def request_delivery(rec):
    """Called in the ledger commit that records the job's first result.

    Only a job that carries this is delivered by the tick. A job that ended under
    an older st has none, so installing this version sends nothing by itself."""
    if rec.get('item') and not requires_alert_evidence(rec) and not ephemeral.launch_requeued(rec['result']):
        rec['evidence_delivery'] = {'state': 'pending', **moment()}


def delivery_pending(rec):
    return ((rec.get('evidence_delivery') or {}).get('state') == 'pending'
            and isinstance(rec.get('result'), dict)
            and (rec.get('report_evidence') or {}).get('state') != 'posted')


def _save(root, name, receipt):
    with ephemeral.lock(root):
        current = ephemeral.read(root, name)
        current['report_evidence'] = receipt
        ephemeral.write(root, current)
        return current


def claim(root, name, was, receipt):
    """Store `receipt` ahead of an external write, if the stored one is still `was`.

    Teardown removes the run lock's file, so that lock alone does not keep two
    deliveries of one ended job apart. The ledger lock's file is never removed."""
    with ephemeral.lock(root):
        current = ephemeral.read(root, name)
        if current is None or current.get('report_evidence') != was:
            raise ephemeral.Refused(f'{name}: its evidence receipt changed meanwhile; nothing written')
        current['report_evidence'] = receipt
        ephemeral.write(root, current)
        return current


def write_child(root, name, rec, create, *, was, alert=False):
    """Claim, create and prove the evidence child. Returns the receipt.

    The time is always read here and never handed in. The start of a whole pass was
    stored once: the wait for an unanswered write then ended minutes early, and a
    write that landed late was sent a second time."""
    receipt = {'state': 'creating', 'kind': 'child', **moment()}
    rec['report_evidence'] = receipt
    claim(root, name, was, dict(receipt))
    try:
        evidence = create(rec, ephemeral.report_text(rec))
        if not isinstance(evidence, str) or not evidence:
            raise ValueError('missing evidence identifier')
        receipt.update(state='created', item=evidence)
        _save(root, name, receipt)
    except Exception as error:
        # An alert's child is never created twice, not even after a write that
        # was never sent, so its receipt keeps the word that stops a retry.
        unsent = isinstance(error, NotWritten) and not alert
        receipt.update(state='not-written' if unsent else 'unknown', error=failure_class(error),
                       **moment())      # no later than this was it sent; the claim is older
        _save(root, name, receipt)
        raise
    return receipt


def write_link(root, name, rec, receipt, post, *, alert=False):
    """Claim and write the one parent comment that links the child."""
    body = summary(rec, receipt['item'])
    was = dict(receipt)
    receipt.update(state='posting', **moment())
    receipt.pop('error', None)
    claim(root, name, was, dict(receipt))
    try:
        post(body)
    except Exception as error:
        unsent = isinstance(error, NotWritten) and not alert
        receipt.update(state='created' if unsent else 'unknown', error=failure_class(error),
                       **moment())
        _save(root, name, receipt)
        raise
    receipt['state'] = 'posted'
    _save(root, name, receipt)


def deliver(root, name, *, create, comment):
    """Claim before each external write: an uncertain acknowledgement is not a retry.

    What this leaves undelivered, result_delivery tries again after a look at the
    board. A repeat of the ending itself never does: it has not looked."""
    with ephemeral.run_lock(root, name):
        rec = ephemeral.read(root, name)
        receipt = rec.get('report_evidence')
        # A recovered receipt must still belong to the original alert job.
        # Verify before claiming a write or accepting an earlier receipt.
        from . import investigate_alert
        alert = requires_alert_evidence(rec)
        if alert:
            investigate_alert.check_job(root, rec)
        if alert and receipt is not None and receipt['state'] == 'created':
            # A restart may have outlived the original readback. Never recreate
            # a child on recovery, even if the tracker cannot prove the edge.
            item = receipt.get('item')
            verify = getattr(create, 'verify', None)
            if (receipt.get('kind') != 'child' or not isinstance(item, str) or not item
                    or verify is None or verify(rec, item, ephemeral.report_text(rec)) != item):
                raise ephemeral.Refused('alert evidence readback unproven')
        if receipt is None:
            receipt = write_child(root, name, rec, create, was=None, alert=alert)
        if receipt['state'] != 'created':
            if receipt['state'] == 'posted':
                return ephemeral.read(root, name)
            raise RuntimeError('report evidence write UNKNOWN; inspect before retrying')
        if alert:
            # The child write and summary can straddle a restart or ledger edit.
            # Never redirect the second write to a different parent.
            current = ephemeral.read(root, name)
            investigate_alert.check_job(root, current)
            if current['item'] != rec['item'] or current['request_id'] != rec['request_id']:
                raise ephemeral.Refused('alert evidence binding changed')
            # The summary goes through the writer so it reaches the proven board.
            post = getattr(create, 'post_summary', None)
            if post is None:
                raise ephemeral.Refused('alert summary writer unavailable')
        write_link(root, name, rec, receipt, alert=alert,
                   post=lambda body: post(rec, body) if alert else comment(rec['item'], body))
        return ephemeral.read(root, name)
