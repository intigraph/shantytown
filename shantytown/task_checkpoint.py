"""Draft publication and durable recovery for source task jobs."""
from contextlib import nullcontext
from pathlib import Path

from . import ephemeral as eph, pr_preflight as preflight


def _save(root, rec):
    with eph.lock(root):
        current = eph.read(root, rec['name'])
        if current is None:
            raise eph.Refused('checkpoint job record disappeared')
        for key in ('end_publication', 'publication', 'pr', 'publication_binding'):
            if key in rec:
                current[key] = rec[key]
        eph.write(root, current)


def snapshot(rec, *, git=eph._git):
    """Commit source changes without accidentally committing the launcher's kit."""
    ws = rec['workspace']

    def read(*args):
        result = git('-C', ws, *args)
        if result.returncode:
            raise eph.Refused('checkpoint Git precondition failed: ' + args[0])
        return result.stdout

    branch = read('symbolic-ref', '--quiet', '--short', 'HEAD').strip()
    expected = (rec.get('publication_binding') or {}).get('branch', f"wt/{rec['name']}")
    if branch not in (expected, f"wt/{rec['name']}") or branch in ('main', 'master'):
        raise eph.Refused('checkpoint source branch differs from job binding')
    # A staged projection must never hitch a ride in the recovery commit.
    staged = read('diff', '--cached', '--name-only', '-z').split('\0')
    changed = read('diff', '--name-only', '-z').split('\0')
    untracked = read('ls-files', '--others', '--exclude-standard', '-z').split('\0')
    paths = []
    for name in sorted(set(staged + changed + untracked) - {''}):
        top = name.split('/', 1)[0].encode()
        kit = top in preflight.KIT_DIRS | preflight.KIT_FILES | preflight.SCRATCH_DIRS
        instruction = top in preflight.KIT_INSTRUCTIONS
        projected = instruction and preflight._only_tooling_block_changed(Path(ws), ws, name)
        if kit or projected:
            if name in staged:
                raise eph.Refused('checkpoint refuses staged launcher files')
            continue
        if instruction:
            raise eph.Refused('checkpoint instruction changes need an explicit source commit')
        paths.append(name)
    if paths:
        read('add', '--', *paths)
        read('commit', '-m', 'wip(task): preserve unfinished source changes')
    return read('rev-parse', 'HEAD').strip()


def publish(rec, head, *, api, git=eph._git):
    """Use the existing publication gates, including metadata and remote read-back."""
    from . import task_publication
    if rec.get('pr'):
        return task_publication.publish(rec, head, gh=api, git=git)
    if (rec.get('job') != 'task' or rec.get('uid_binding')
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)):
        raise eph.Refused('draft checkpoint requires a live attended task job')
    item = rec.get('item')
    if not isinstance(item, str) or not preflight.BEAD.fullmatch(item):
        raise eph.Refused('checkpoint item must be a concrete work-item ID')
    ws = rec.get('workspace')
    if not ws or preflight.git(ws, 'rev-parse', 'HEAD') != head:
        raise eph.Refused('checkpoint HEAD differs from tested commit')
    branch = preflight.git(ws, 'symbolic-ref', '--short', 'HEAD')
    if branch != f"wt/{rec['name']}":
        raise eph.Refused('checkpoint source branch differs from job binding')
    result = preflight.run(ws, rec['repo'], 'main', item,
                           'Work in progress. Focused checks and remaining validation are recorded separately.',
                           'wip(task): preserve source progress', [], create=True, draft=True, api=api)
    info = api(f"repos/{rec['repo']}/pulls/{result['number']}")
    binding = task_publication.pr_binding(rec['repo'], result['number'], info,
                                          forge=rec.get('forge', 'github'))
    if binding['head'] != head or binding['branch'] != branch:
        raise eph.Refused('draft publication read-back UNKNOWN')
    return {**binding, 'verified': True, 'url': result['created']}


def preserve(root, rec, *, api=None, api_context=None):
    """One attempt per ending; a refusal remains evidence, never a retry route."""
    if (rec.get('job') != 'task' or rec.get('uid_binding') or not rec.get('workspace')
            or not rec.get('repo') or not Path(rec['workspace']).is_dir()):
        return ''
    if rec.get('end_publication'):
        return ''
    outcome = {'state': 'unpublished', 'reason': 'checkpoint interrupted; inspect before retrying'}
    rec['end_publication'] = outcome
    _save(root, rec)
    try:
        head = snapshot(rec)
        if rec.get('publication_refusal'):
            raise eph.Refused(rec['publication_refusal'])
        base = rec.get('worktree_base_sha')
        if base == head and not rec.get('pr'):
            rec['end_publication'] = {'state': 'no-work', 'head': head}
            _save(root, rec)
            return 'end publication: no-work'
        receipt = rec.get('publication') or {}
        if receipt.get('verified') is True and receipt.get('head') == head and receipt.get('pr'):
            outcome = {'state': 'published', 'head': head, 'pr': receipt['pr']}
        else:
            if receipt.get('verified') and receipt.get('pr'):
                rec['pr'] = receipt['pr']
                rec['publication_binding'] = {key: receipt[key] for key in ('repo', 'pr', 'branch', 'head')}
            with (api_context() if api_context else nullcontext(api)) as request:
                receipt = publish(rec, head, api=request)
            rec['publication'] = receipt
            rec['pr'] = receipt['pr']
            rec['publication_binding'] = {key: receipt[key] for key in ('repo', 'pr', 'branch', 'head')}
            outcome = {'state': 'published', 'head': head, 'pr': receipt['pr']}
    except Exception as error:  # Ending and retention must survive failed publication.
        outcome['reason'] = f'{type(error).__name__}: {error}'[:300]
    rec['end_publication'] = outcome
    _save(root, rec)
    return 'end publication: ' + outcome['state'] + ('; ' + outcome['reason'] if 'reason' in outcome else '')


def resume(root, rec):
    """Select the latest recorded draft; admission revalidates its actual head."""
    if rec.get('job') != 'task' or rec.get('pr') or rec.get('uid_binding'):
        return
    previous = [row for row in eph.records(root)
                if row.get('name') != rec['name'] and row.get('item') == rec.get('item')
                and row.get('repo') == rec.get('repo') and row.get('forge') == rec.get('forge')
                and row.get('result') and (row.get('publication') or {}).get('verified')
                and (row.get('publication') or {}).get('pr')]
    if previous:
        latest = max(previous, key=lambda row: row.get('spawned_at', 0))
        rec['pr'] = latest['publication']['pr']
        rec['resumed_from'] = latest['name']
