"""One durable evidence item and one bounded parent receipt per job run."""
from . import ephemeral


def requires_alert_evidence(rec):
    from . import investigate_alert
    return investigate_alert.alert_ticket(rec) or investigate_alert.bound_triage(rec)


def summary(rec, evidence):
    result = rec['result']
    publication = rec.get('publication') or rec.get('end_publication') or {}
    repo = publication.get('repo') or rec.get('repo')
    pr = publication.get('pr') or rec.get('pr')
    head = publication.get('head') or rec.get('head')
    parts = [f"Ephemeral {rec['job']}: {result['verdict'].upper()}."]
    if repo and pr:
        parts.append(f'PR: {repo}#{pr}.')
    if head:
        parts.append(f'SHA: {head}.')
    pointer = f" Evidence: {evidence}."
    if len(pointer) > 400:
        raise ValueError('evidence identifier exceeds receipt budget')
    if repo and pr and len(' '.join(parts) + pointer) > 600:
        parts[1] = f'PR: #{pr}.'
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
            except Exception:
                receipt['state'] = 'unknown'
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
        except Exception:
            receipt['state'] = 'unknown'
            _save(root, name, receipt)
            raise
        receipt['state'] = 'posted'
        _save(root, name, receipt)
        return ephemeral.read(root, name)
