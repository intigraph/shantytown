"""Draft publication and durable recovery for source task jobs."""
import re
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


WIP_TITLE = 'wip(task): preserve source progress'
WIP_BODY = 'Work in progress. Focused checks and remaining validation are recorded separately.'
# Conventional Commits types. 'wip' is deliberately absent: the snapshot commit
# is a recovery marker, and a DONE PR carrying it fails every title check.
CONVENTIONAL = re.compile(r'(feat|fix|perf|refactor|docs|test|chore|ci|build|style|revert)'
                          r'(\([^()\s][^()\r\n]*\))?!?: \S.*')


def final_metadata(rec, head, summary):
    """Title and body for a DONE ending, taken from the job's own record.

    DONE jobs whose own --publish never landed ended as WIP drafts that no title
    check accepts, so CI never ran and each PR needed a hand retitle. Refuse
    rather than invent a title: the head subject is what the author chose.
    """
    ws = rec.get('workspace')
    if not ws or preflight.git(ws, 'rev-parse', 'HEAD') != head:
        raise eph.Refused('checkpoint HEAD differs from tested commit')
    title = preflight.git(ws, 'log', '-1', '--format=%s', head).strip()
    if not CONVENTIONAL.fullmatch(title):
        raise eph.Refused('DONE publication refused: head commit subject is not a conventional '
                          'type(scope): summary title; commit the finished change with one')
    body = (summary or '').strip()
    if not body:
        raise eph.Refused('DONE publication refused: the result summary is empty')
    return title, body


METADATA_BODY_MAX = 60000


def update_metadata(rec, receipt, title, body, *, api):
    """Set the job's own PR title and/or body after a verified publication.

    Task jobs may not run `gh pr edit` or `gh api` (exec policy), yet the task
    prompt requires a "Pre-existing failures" section in the PR body and CI
    rejects the WIP title. 15 jobs in three days ended blocked on exactly that
    (aegis-n27d.8.2 M1). The update runs the same gates as finalize(): the
    public-text guard, the item trailer, the head still being the published
    head, and a read-back. It never changes draft state; a DONE ending still
    finalizes."""
    from . import publication_text, task_publication
    if title is None and body is None:
        return receipt
    if title is not None and not CONVENTIONAL.fullmatch(title):
        raise eph.Refused('PR title must be a conventional type(scope): summary title')
    if body is not None and (not body.strip() or len(body.encode()) > METADATA_BODY_MAX):
        raise eph.Refused('PR body must be nonempty and at most 60000 bytes')
    repo, pr, forge = rec['repo'], receipt['pr'], rec.get('forge', 'github')
    fields = [(name, value) for name, value in (('PR title', title), ('PR body', body)) if value is not None]
    try:
        public = publication_text.public_target(api, repo, forge=forge)
        publication_text.scan(fields, item_exists=publication_text.item_checker(), public=public)
    except publication_text.Refused as error:
        raise eph.Refused(str(error)) from None
    patch = {}
    if title is not None:
        patch['title'] = title
    if body is not None:
        try:
            patch['body'] = body + preflight.item_trailer(body, rec['item'], public)
        except preflight.Refused as error:
            raise eph.Refused(str(error)) from None
    path = f'repos/{repo}/pulls/{pr}'

    def bound(info):
        current = task_publication.pr_binding(repo, pr, info, forge=forge)
        if current['head'] != receipt['head'] or current['branch'] != receipt['branch']:
            raise eph.Refused('PR head moved after publication; metadata unchanged')
        return info

    bound(api(path))
    api(path, patch, method='PATCH')
    info = bound(api(path))
    if ('title' in patch and info.get('title') != patch['title']
            or 'body' in patch and (info.get('body') or '').strip() != patch['body'].strip()):
        raise eph.Refused('PR metadata read-back UNKNOWN; inspect the PR before retrying')
    return {**receipt, 'metadata': sorted(patch)}


def finalize(rec, receipt, title, body, *, api):
    """Bring an existing job PR to its DONE state: real title/body, not draft.

    GitHub does not re-run checks when a draft is merely undrafted after a stale
    title failed them. The PATCH emits `edited` and markPullRequestReadyForReview
    emits `ready_for_review`; CI workflows must listen on both to see the final title.
    """
    from . import publication_text, task_publication
    repo, pr, forge = rec['repo'], receipt['pr'], rec.get('forge', 'github')
    try:
        public = publication_text.public_target(api, repo, forge=forge)
        publication_text.scan([('PR title', title), ('PR body', body)],
                              item_exists=publication_text.item_checker(), public=public)
    except publication_text.Refused as error:
        raise eph.Refused(str(error)) from None
    try:
        body += preflight.item_trailer(body, rec['item'], public)
    except preflight.Refused as error:
        raise eph.Refused(str(error)) from None
    path = f'repos/{repo}/pulls/{pr}'

    def bound(info):
        current = task_publication.pr_binding(repo, pr, info, forge=forge)
        if current['head'] != receipt['head'] or current['branch'] != receipt['branch']:
            raise eph.Refused('final publication binding moved; inspect before retrying')
        return info

    info = bound(api(path))
    api(path, {'title': title, 'body': body}, method='PATCH')
    if forge != 'forgejo' and info.get('draft'):
        node = info.get('node_id')
        if not isinstance(node, str) or not node:
            raise eph.Refused('PR node identity missing; draft state unchanged')
        api('graphql', {'query': 'mutation($id:ID!){markPullRequestReadyForReview('
                                 'input:{pullRequestId:$id}){pullRequest{id isDraft}}}',
                        'variables': {'id': node}})
    info = bound(api(path))
    if info.get('title') != title or info.get('draft') or (info.get('body') or '').strip() != body.strip():
        raise eph.Refused('final publication read-back UNKNOWN; inspect the PR before retrying')
    return {**receipt, 'final': True}


def publish(rec, head, *, api, git=eph._git, verdict=None, summary=''):
    """Use the existing publication gates, including metadata and remote read-back.

    Only a DONE verdict finalizes; every other ending keeps the WIP draft.
    """
    from . import task_publication
    final = verdict == 'done'
    if final:
        title, body = final_metadata(rec, head, summary)
    else:
        title, body = WIP_TITLE, WIP_BODY
    if not rec.get('pr') and rec.get('job') == 'task' and rec.get('workspace'):
        # aegis-n27d.8.2 P3: this job already created its draft, but the ledger
        # inside the sandbox does not show the PR until the supervisor merges
        # the receipt. Without this, the next --publish re-entered PR creation,
        # whose preflight refused because the new tested commit is not the
        # draft branch head ("push the exact candidate branch ...": 8 jobs,
        # 3.0 h in three days). Continue on the job's own draft instead: the
        # existing-PR path re-proves the branch, head, ancestry and lease
        # against the forge before it pushes.
        own = task_publication.pending_receipt(rec, rec['workspace'])
        if own is not None and own['branch'] == f"wt/{rec['name']}":
            rec = {**rec, 'pr': own['pr'],
                   'publication_binding': {key: own[key] for key in ('repo', 'pr', 'branch', 'head')}}
    if rec.get('pr'):
        receipt = task_publication.publish(rec, head, gh=api, git=git)
        return finalize(rec, receipt, title, body, api=api) if final else receipt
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
    result = preflight.run(ws, rec['repo'], 'main', item, body, title, [],
                           create=True, draft=not final, api=api)
    info = api(f"repos/{rec['repo']}/pulls/{result['number']}")
    binding = task_publication.pr_binding(rec['repo'], result['number'], info,
                                          forge=rec.get('forge', 'github'))
    if binding['head'] != head or binding['branch'] != branch:
        raise eph.Refused('draft publication read-back UNKNOWN')
    receipt = {**binding, 'verified': True, 'url': result['created']}
    return {**receipt, 'final': True} if final else receipt


def preserve(root, rec, *, api=None, api_context=None, verdict=None, summary=''):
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
        if (receipt.get('verified') is True and receipt.get('head') == head and receipt.get('pr')
                and verdict != 'done'):
            outcome = {'state': 'published', 'head': head, 'pr': receipt['pr']}
        else:
            if receipt.get('verified') and receipt.get('pr'):
                rec['pr'] = receipt['pr']
                rec['publication_binding'] = {key: receipt[key] for key in ('repo', 'pr', 'branch', 'head')}
            with (api_context() if api_context else nullcontext(api)) as request:
                receipt = publish(rec, head, api=request, verdict=verdict, summary=summary)
            rec['publication'] = receipt
            rec['pr'] = receipt['pr']
            rec['publication_binding'] = {key: receipt[key] for key in ('repo', 'pr', 'branch', 'head')}
            outcome = {'state': 'published', 'head': head, 'pr': receipt['pr']}
            if receipt.get('final'):
                outcome['final'] = True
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
