"""Verified result comments and one bounded notification pointer per job run."""
from . import ephemeral


COMMENT_BYTES = 16000


def comment_parts(body):
    """Keep UTF-8 characters intact and reserve room for numbered headers."""
    raw = body.encode('utf-8')
    if len(raw) <= COMMENT_BYTES:
        return [body]
    chunks = []
    while raw:
        chunk = raw[:COMMENT_BYTES - 80].decode('utf-8', errors='ignore')
        chunks.append(chunk)
        raw = raw[len(chunk.encode('utf-8')):]
    return [f"Result part {index}/{len(chunks)}\n{chunk}"
            for index, chunk in enumerate(chunks, 1)]


def summary(rec, evidence):
    result = rec['result']
    publication = rec.get('publication') or {}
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
        if investigate_alert.alert_ticket(rec):
            investigate_alert.check_job(root, rec)
        if receipt is None:
            receipt = {'state': 'creating'}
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
        receipt['state'] = 'posted'
        _save(root, name, receipt)
        return ephemeral.read(root, name)
