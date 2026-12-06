"""Shared advisory epic focus; parent traversal never infers IDs from spelling."""
from datetime import datetime, timezone


def configured(root):
    from .config import load_or_default
    cfg, error = load_or_default(root)
    if error:
        raise ValueError('focus epic configuration UNKNOWN')
    return cfg.fleet.focus_epics


def focus_ids(rows, explicit=()):
    return tuple(explicit) or tuple(sorted(r['id'] for r in rows
        if r.get('issue_type') == 'epic' and r.get('lane') in ('now', 'next')
        and r.get('status') not in ('closed', 'tombstone')))


def belongs(row, focus, by_id):
    seen = set()
    ident = row['id']
    while ident and ident not in seen:
        if ident in focus:
            return True
        seen.add(ident)
        ident = by_id.get(ident, {}).get('parent')
    return False


def report(rows, explicit=(), *, now=None):
    now = now or datetime.now(timezone.utc)
    focus = focus_ids(rows, explicit)
    by_id = {r['id']: r for r in rows}
    if not focus:
        return ['focus epics: none configured or observed in now/next']
    lines = []
    for ident in focus:
        epic = by_id.get(ident)
        if epic is None:
            lines.append(f'focus epic {ident}: UNKNOWN (outside snapshot)')
            continue
        children = [r for r in rows if r['id'] != ident and belongs(r, {ident}, by_id)
                    and r.get('status') != 'tombstone']
        critical = [r for r in children if 'critical-path' in (r.get('labels') or [])]
        closed = sum(r.get('status') == 'closed' for r in children)
        critical_closed = sum(r.get('status') == 'closed' for r in critical)
        try:
            created = datetime.fromisoformat(epic['created_at'].replace('Z', '+00:00'))
            days = str(max(0, (now - created).days))
        except (KeyError, TypeError, ValueError):
            days = 'UNKNOWN'
        lines.append(f'focus epic {ident}: children {len(children)-closed} open / {closed} closed; '
                     f'critical-path {len(critical)-critical_closed} open / {critical_closed} closed; '
                     f'days open {days}')
    for row in sorted(rows, key=lambda r: r['id']):
        if row.get('status') in ('closed', 'tombstone') or belongs(row, focus, by_id):
            continue
        if row.get('lane') == 'ops' or (row.get('priority') in (0, '0')
                                      and row.get('issue_type') == 'incident'):
            continue
        if row.get('status') in ('in_progress', 'hooked'):
            lines.append(f"OFF-FOCUS dispatch: {row['id']}")
        if row.get('lane') == 'next':
            lines.append(f"OFF-FOCUS next: {row['id']}")
    return lines
