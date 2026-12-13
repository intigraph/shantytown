"""One durable evidence item and one bounded parent receipt per job run."""
from . import ephemeral

#: Result causes that end a job before its agent ever started. The st
#: controller records these results itself, under the job's name, so the
#: summary must say plainly that the job did no work.
NEVER_RAN = ("launch refused", "launch failed")
NEVER_RAN_NOTE = "{cause} before start; the job never ran; result recorded by the st controller."


def summary(rec, evidence):
    result = rec['result']
    publication = rec.get('publication') or rec.get('end_publication') or {}
    repo = publication.get('repo') or rec.get('repo')
    pr = publication.get('pr') or rec.get('pr')
    head = publication.get('head') or rec.get('head')
    parts = [f"Ephemeral {rec['job']}: {result['verdict'].upper()}."]
    if result.get('cause') in NEVER_RAN:
        parts.append(NEVER_RAN_NOTE.format(cause=result['cause'].capitalize()))
    if repo and pr:
        parts.append(f'PR: {repo}#{pr}.')
    if head:
        parts.append(f'SHA: {head}.')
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
        body = summary(rec, receipt['item'])
        receipt['state'] = 'posting'
        _save(root, name, receipt)
        try:
            comment(rec['item'], body)
        except Exception:
            receipt['state'] = 'unknown'
            _save(root, name, receipt)
            raise
        receipt['state'] = 'posted'
        _save(root, name, receipt)
        return ephemeral.read(root, name)
