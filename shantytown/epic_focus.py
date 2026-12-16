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


def report(rows, explicit=(), *, now=None, critical_path_label="critical-path",
           ops_lane_label="lane:ops"):
    now = now or datetime.now(timezone.utc)
    focus = focus_ids(rows, explicit)
    by_id = {r['id']: r for r in rows}
    if not focus:
        return ['focus epics: none configured or observed in now/next']
    lines = []
    for ident in focus[:10]:
        epic = by_id.get(ident)
        if epic is None:
            lines.append(f'focus epic {ident}: UNKNOWN (outside snapshot)')
            continue
        children = [r for r in rows if r['id'] != ident and belongs(r, {ident}, by_id)
                    and r.get('status') != 'tombstone']
        critical = [r for r in children if critical_path_label in (r.get('labels') or [])]
        closed = sum(r.get('status') == 'closed' for r in children)
        critical_closed = sum(r.get('status') == 'closed' for r in critical)
        try:
            created = datetime.fromisoformat(epic['created_at'].replace('Z', '+00:00'))
            days = str(max(0, (now - created).days))
        except (KeyError, TypeError, ValueError):
            days = 'UNKNOWN'
        critical_text = (f'critical-path {len(critical)-critical_closed} open / {critical_closed} closed'
                         if critical else 'critical path: not marked (UNKNOWN)')
        lines.append(f'focus epic {ident}: children {len(children)-closed} open / {closed} closed; '
                     f'{critical_text}; '
                     f'days open {days}')
    if len(focus) > 10:
        lines.append(f'focus epics: +{len(focus) - 10} more')
    off_focus, finishing = {}, {}
    for row in rows:
        if row.get('status') in ('closed', 'tombstone') or belongs(row, focus, by_id):
            continue
        if (row.get('lane') == 'ops' or ops_lane_label in (row.get('labels') or [])
                or (row.get('priority') in (0, '0')
                    and (row.get('issue_type') == 'incident' or row.get('directive_links')))):
            continue
        owner = row.get('assignee') or 'unassigned'
        if row.get('status') == 'in_progress':
            finishing.setdefault(owner, set()).add(row['id'])
        elif row.get('status') == 'hooked' or row.get('lane') == 'next':
            off_focus.setdefault(owner, set()).add(row['id'])
    lines.extend(_owner_summary('OFF-FOCUS', off_focus))
    lines.extend(_owner_summary('in progress, finishing', finishing))
    return lines


def _owner_summary(label, groups):
    # A large board must not turn an advisory into hundreds of notification lines.
    ordered = sorted(groups, key=lambda owner: (-len(groups[owner]), owner))
    lines = [f'{label}: {sum(map(len, groups.values()))} total across {len(groups)} owners']
    for owner in ordered[:10]:
        ids = sorted(groups[owner])
        examples = ', '.join(ids[:5])
        extra = f'; +{len(ids) - 5} more' if len(ids) > 5 else ''
        lines.append(f'{label} owner {owner}: {len(ids)}; examples: {examples}{extra}')
    if len(ordered) > 10:
        lines.append(f'{label}: +{len(ordered) - 10} more owners')
    return lines
