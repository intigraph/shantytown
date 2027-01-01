"""One durable evidence item and one bounded parent receipt per job run."""
import subprocess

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


def failure_class(error):
    """A bounded, argv-free cause: TimeoutExpired's text embeds the command,
    which holds the whole report body."""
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


def _save(root, name, receipt):
    with ephemeral.lock(root):
        current = ephemeral.read(root, name)
        current['report_evidence'] = receipt
        ephemeral.write(root, current)
        return current


def deliver(root, name, *, create, comment):
    """Claim before each external write: an uncertain acknowledgement is not a retry."""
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
            receipt = {'state': 'creating', 'kind': 'child'}
            rec['report_evidence'] = receipt
            _save(root, name, receipt)
            try:
                evidence = create(rec, ephemeral.report_text(rec))
                if not isinstance(evidence, str) or not evidence:
                    raise ValueError('missing evidence identifier')
                receipt.update(state='created', item=evidence)
                _save(root, name, receipt)
            except Exception as error:
                receipt.update(state='unknown', error=failure_class(error))
                _save(root, name, receipt)
                raise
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
        body = summary(rec, receipt['item'])
        receipt['state'] = 'posting'
        _save(root, name, receipt)
        try:
            if alert:
                post(rec, body)
            else:
                comment(rec['item'], body)
        except Exception as error:
            receipt.update(state='unknown', error=failure_class(error))
            _save(root, name, receipt)
            raise
        receipt['state'] = 'posted'
        _save(root, name, receipt)
        return ephemeral.read(root, name)
