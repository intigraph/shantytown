"""Draft publication and durable recovery for source task jobs."""
from . import publication_providers as providers
import re
from contextlib import nullcontext
from pathlib import Path

from . import ephemeral as eph, pr_preflight as preflight


def _save(root, rec, *, publication_items=None, board_binding=False):
    with eph.lock(root):
        current = eph.read(root, rec['name'])
        if current is None:
            raise eph.Refused('checkpoint job record disappeared')
        for key in ('end_publication', 'publication', 'pr', 'publication_binding', 'branch_checkpoint'):
            if key in rec:
                current[key] = rec[key]
        # A restarted ending must earn its own snapshot even if an earlier
        # checkpoint reached the forge before the process died.
        current.pop('board_binding', None)
        current.pop('board_binding_intent', None)
        eph.write(root, current)
        if publication_items is not None:
            from . import publication_binding
            try:
                document = publication_binding.publish(root, current, publication_items,
                                                       board_binding=board_binding)
                if board_binding and document:
                    # Repairs replace the branch file. Retries need this publisher's snapshot.
                    current.pop('board_binding_intent', None)
                    current['board_binding'] = document
                    eph.write(root, current)
            except (OSError, ValueError, eph.Refused, TypeError, AttributeError) as error:
                # A failed private projection cannot undo a verified forge write.
                return f'private publication binding UNKNOWN ({type(error).__name__})'


def snapshot(rec, *, git=eph._git, left=None):
    """Commit source changes without accidentally committing the launcher's kit.

    Instruction files that carry only st's projected block stay uncommitted;
    their names are appended to `left` so the ending can report them."""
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
            if projected and left is not None:
                left.append(name)
            continue
        if instruction:
            raise eph.Refused('checkpoint instruction changes need an explicit source commit')
        paths.append(name)
    if paths:
        read('add', '--', *paths)
        read('commit', '-m', 'wip(task): preserve unfinished source changes')
    return read('rev-parse', 'HEAD').strip()


# The placeholder must itself pass the PR title lint: a checkpoint whose final
# metadata never landed used to red every CI job with a 'wip' type.
WIP_TITLE = 'chore(task): preserve source progress'
WIP_BODY = 'Work in progress. Focused checks and remaining validation are recorded separately.'
# Conventional Commits types. 'wip' is deliberately absent: the snapshot commit
# is a recovery marker, and a DONE PR carrying it fails every title check.
CONVENTIONAL = re.compile(r'(feat|fix|perf|refactor|docs|test|chore|ci|build|style|revert)'
                          r'(\([^()\s][^()\r\n]*\))?!?: \S.*')


# Release significance, most significant first. A squash merge lands under the
# PR title, so release-please classes the whole PR by it: a PR titled with its
# newest commit ("style: satisfy clippy" on top of a perf change) was released
# under Style, and follow-on jobs renamed a feat PR to fix, refactor, then test.
SIGNIFICANCE = ('feat', 'fix', 'perf', 'refactor')


def significance(title):
    """Sort key for a conventional title: lower is more release-significant.

    A breaking marker outranks every type because it alone forces a major bump."""
    title = (title or '').strip()
    match = CONVENTIONAL.fullmatch(title)
    if not match:
        return (2, len(SIGNIFICANCE))
    kind = match.group(1)
    breaking = title[match.end(2) if match.group(2) else match.end(1)] == '!'
    return (0 if breaking else 1, SIGNIFICANCE.index(kind) if kind in SIGNIFICANCE else len(SIGNIFICANCE))


def pr_title(subjects):
    """The PR-wide title among the job's own commit subjects, newest first.

    The most significant conventional subject wins; among equals the newest is
    the author's latest wording. Non-conventional subjects (the wip snapshot)
    never title a PR, and neither does the checkpoint placeholder: a commit that
    copies WIP_TITLE passes lint, and as the newest chore it outranked an older
    docs or test subject that actually described the change."""
    titles = [subject for subject in map(str.strip, subjects)
              if subject != WIP_TITLE and CONVENTIONAL.fullmatch(subject)]
    return min(titles, key=significance, default='')


# Forgejo's default work-in-progress prefixes, matched case-insensitively as it does.
_DRAFT_PREFIX = re.compile(r'^(?:WIP:|\[WIP\])\s*', re.IGNORECASE)


def _draft_prefix(title):
    """The work-in-progress prefix on a title, normalized to 'WIP: ' style, or ''."""
    match = _DRAFT_PREFIX.match((title or '').strip())
    return match.group(0).strip() + ' ' if match else ''


def _is_draft(info, forge):
    """Whether the PR is a draft. On Forgejo the title prefix IS the draft flag."""
    return bool(info.get('draft')) or (providers.provider_for(forge).title_drafts and bool(_draft_prefix(info.get('title'))))


def _parked(info, forge):
    """A draft someone chose, as opposed to a job's own checkpoint placeholder.

    Publication rewrote two parked Forgejo PRs' titles without their WIP:
    prefix, which un-drafted them and made gated changes landable. Only the
    checkpoint placeholder draft is a job's to promote; every other draft stays
    a draft until a person un-drafts it."""
    if not _is_draft(info, forge):
        return False
    bare = _DRAFT_PREFIX.sub('', (info.get('title') or '').strip())
    return bare != WIP_TITLE


def _still_draft(info, forge):
    """Whether a read-back shows the PR still a draft.

    An explicit draft=false is the forge's own answer and outranks the title:
    a WIP: title on a Forgejo instance whose configured markers no longer
    include it reads as a draft to _is_draft yet is landable."""
    return info.get('draft') is not False and _is_draft(info, forge)


def _draft_title(info, forge, title):
    """The title to write over a draft so it stays a draft, or None to keep the title.

    A Forgejo instance may configure markers other than WIP:/[WIP]. Writing the
    bare title over such a marker un-drafted the PR before any read-back could
    refuse, so a marker this code cannot reproduce keeps the existing title."""
    if not providers.provider_for(forge).title_drafts:
        return title
    prefix = _draft_prefix(info.get('title'))
    return prefix + title if prefix else None


def _real_title(title):
    """The existing PR title as a keepable conventional title, or '' for a placeholder.

    Forgejo marks drafts with a WIP: prefix, so the title under it is judged."""
    title = _DRAFT_PREFIX.sub('', (title or '').strip())
    if title == WIP_TITLE or not CONVENTIONAL.fullmatch(title):
        return ''
    return title


def kept_title(current, proposed, *, scope_change=False):
    """The title an existing PR should carry after a later publication.

    A PR title describes the whole PR, and the PR already has one. A later job
    may replace it only by declaring a scope change, and never with a less
    significant type. A placeholder or non-conventional title is not a choice
    anyone made, so the proposed title replaces it."""
    existing = _real_title(current)
    if not existing:
        return proposed
    if scope_change and significance(proposed) <= significance(existing):
        return proposed
    return existing


# Receipts can share a line with the change and its test results. Match
# their status syntax so a description of the reporting code survives.
_GATE_NAME = (r'(?:internal gates?|deployment preflight|(?:per-job )?Shuttle key check|'
              r'shuttle_run|task-order|hook pairing)')
# Inline copies end at sentence boundaries. A dot inside a file name is data.
_RECEIPT_DETAIL = r'(?:[^.;]|[.;](?=\S))+'
_REPORT_RECEIPT = re.compile(
    r'(?:(?:^|[ \t])(?:'
    rf'publication recorded(?:; tested head [\da-f]+, published head [\da-f]+: {_RECEIPT_DETAIL})?'
    rf'|publication receipt retained: {_RECEIPT_DETAIL}'
    r'|(?:SKIPPED|MISSING|PASSED|FAILED): (?:per-job )?Shuttle key check(?: \(source-only work\))?'
    r')|'
    # Without a colon, only a standalone status is distinguishable from prose.
    rf'(?:(?:^|[ \t]){_GATE_NAME}:|(?:^|(?<=[.;]))[ \t]*{_GATE_NAME}) '
    r'(?:passed|failed|skipped|missing|unknown|error|ok)'
    r')(?:[.;](?=\s|$)|\s*$)', re.I)


def _description(summary):
    """Keep report bookkeeping on the evidence item, including appended receipts."""
    from .entities_used import FENCE
    lines = []
    in_block = False
    for line in summary.splitlines():
        if in_block:
            in_block = line.strip() != '```'
        elif line.strip() == '```' + FENCE:
            in_block = True
        else:
            cleaned = _REPORT_RECEIPT.sub('', line)
            if cleaned == line:
                lines.append(line)
            elif cleaned.strip():
                lines.append(cleaned.strip())
    return '\n'.join(lines).strip()


def final_metadata(rec, head, summary):
    """Title and body for a DONE ending, taken from the job's own record.

    DONE jobs whose own --publish never landed ended as WIP drafts that no title
    check accepts, so CI never ran and each PR needed a hand retitle. Refuse
    rather than invent a title. A title and body the job declared with
    --publish --pr-title/--pr-body-file come first: two safety and quota fixes
    opened titled after an incidental test-fixture commit, because the newest
    subject of equal significance won. Without a declaration, the most
    release-significant conventional subject the job committed describes the
    PR (pr_title). The automatic snapshot commit on top of a finished change
    must not hide it and strand the WIP draft.
    """
    ws = rec.get('workspace')
    if not ws or preflight.git(ws, 'rev-parse', 'HEAD') != head:
        raise eph.Refused('checkpoint HEAD differs from tested commit')
    declared_title, declared_body = declared_metadata(rec)
    title = declared_title
    if not title:
        base = rec.get('worktree_base_sha')
        span = f'{base}..{head}' if base else head
        subjects = preflight.git(ws, 'log', '--format=%s', '-n', '50', span).splitlines()
        title = pr_title(subjects)
    if not CONVENTIONAL.fullmatch(title):
        raise eph.Refused('DONE publication refused: head commit subject is not a conventional '
                          'type(scope): summary title; commit the finished change with one')
    from .bound_haul import completed, draft, handed_off
    if finished := handed_off(rec):
        # This summary is the controller's boundary line. It ranks other work
        # and says nothing about the change.
        summary = '\n'.join(row['summary'] for row in finished)
    body = (declared_body or summary or '').strip()
    if not body:
        raise eph.Refused('DONE publication refused: the result summary is empty')
    if not declared_body:
        body = _description(body) or title
    if rec.get("bound_haul"):
        # Public metadata must not include tracker identifiers.
        body += "\n\nCompleted members\n" + "".join(
            f"\n- {row['title']}" for row in completed(rec))
        if finished:
            # A failed member can leave commits here. Tell the reviewer.
            body += "\n\nNot finished here\n" + "".join(
                f"\n- {row['title']}" for row in rec["bound_haul"]["members"] if row not in finished)
            if draft(rec):
                body += ("\n\nThis is a draft because this branch can hold commits "
                         "of a change that is not finished.")
    return title, body


METADATA_BODY_MAX = 60000
DECLARED_FILE = '.work/pr-metadata.json'
_DECLARED_MAX = 70000


def declare_metadata(rec, title, body):
    """Keep the title/body a job declared before its PR exists, for the DONE ending.

    --publish before the PR opens used to answer "metadata_deferred" and then
    drop the title and body, so the PR opened titled from a commit subject.
    The ledger is read-only inside the sandbox; like the publication receipt,
    the declaration lives in the job's own .work. A later declaration replaces
    only the fields it names."""
    if title is not None and not CONVENTIONAL.fullmatch(title):
        raise eph.Refused('PR title must be a conventional type(scope): summary title')
    if body is not None and (not body.strip() or len(body.encode()) > METADATA_BODY_MAX):
        raise eph.Refused('PR body must be nonempty and at most 60000 bytes')
    old_title, old_body = declared_metadata(rec)
    doc = {**_declared_doc(rec), 'title': title if title is not None else old_title,
           'body': body if body is not None else old_body}
    return _write_declared(rec, doc)


def record_body_set(rec, pr):
    """Mark that this job set PR #pr's body itself, for the DONE ending.

    A job on an existing PR wrote install notes and deployment values into the
    body with --publish --pr-body-file; its DONE ending then replaced that body
    with the report summary and the notes were lost without a word. The marker
    lets private PRs keep the body and add the summary below it. It is kept
    apart from the declared body, which replaces the summary on a new PR."""
    return _write_declared(rec, {**_declared_doc(rec), 'body_set_on': pr})


def body_set_on(rec):
    """The PR number whose body this job set during its run, or None."""
    pr = _declared_doc(rec).get('body_set_on')
    return pr if isinstance(pr, int) and not isinstance(pr, bool) else None


def _write_declared(rec, doc):
    import json
    import os
    import tempfile
    doc = {**doc, 'job': rec['name']}
    path = Path(rec['workspace']) / DECLARED_FILE
    path.parent.mkdir(exist_ok=True)
    if path.parent.is_symlink():
        raise eph.Refused('PR metadata directory is a symlink')
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pr-metadata-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(doc, stream)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return str(path)


def _declared_doc(rec):
    """This job's declaration document, or {} when absent or unusable.

    The supervisor reads this from a job-writable tree: no symlinks, a size
    bound and this job's name, or it is ignored."""
    import json
    import os
    ws = rec.get('workspace')
    if not ws:
        return {}
    path = Path(ws) / DECLARED_FILE
    try:
        if path.parent.is_symlink():
            return {}
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            raw = stream.read(_DECLARED_MAX + 1)
        doc = json.loads(raw) if len(raw) <= _DECLARED_MAX else None
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get('job') != rec.get('name'):
        return {}
    return doc


def declared_metadata(rec):
    """The (title, body) this job declared, each None when absent or unusable.

    Beyond _declared_doc's checks, a non-conventional title is ignored. The
    sanitizer still scans whatever is used before any forge write."""
    doc = _declared_doc(rec)
    title, body = doc.get('title'), doc.get('body')
    title = title.strip() if isinstance(title, str) and CONVENTIONAL.fullmatch(title.strip()) else None
    body = body if isinstance(body, str) and body.strip() else None
    return title, body


SUMMARY_HEADING = '## Result summary'
# The heading alone cannot say who wrote it: a job's body that quoted it, showed
# it in a code block or kept a report section of its own lost everything after
# its first occurrence. The marker line is st's, so only st's section is cut.
SUMMARY_MARKER = '<!-- st:result-summary -->'
SUMMARY_SECTION = f'{SUMMARY_MARKER}\n{SUMMARY_HEADING}'


def _last_unfenced_marker(body, marker):
    """Return the last marker offset and the fence to close before appending.

    Only a completed example protects a marker. Older private endings could
    append a real report or link after an unmatched opening fence.
    """
    from .entities_used import markdown_fence_after
    fence, pending, start, offset = None, None, None, 0
    for line in body.splitlines(keepends=True):
        bare = line.rstrip('\r\n')
        fence = markdown_fence_after(bare, fence)
        if fence is None:
            pending = None
            if bare.rstrip() == marker:
                start = offset
        elif bare.rstrip() == marker:
            pending = offset
        offset += len(line)
    if pending is not None:
        return pending, fence
    # A fence opened in the discarded report needs no closer in the prefix.
    return start, fence if start is None else None


def kept_body(current, summary):
    """The PR body a job set during its run, with the ending's summary below it.

    A section an earlier ending added is replaced, not repeated, and a trailing
    item link is dropped so the caller appends exactly one. Returns None when
    nothing of the job's own body remains, or when the result would exceed the
    forge limit (then the caller keeps the current body as it is)."""
    base = re.sub(r'(?:\n|\A)\s*Bead:\s*\S+\s*\Z', '', current or '')
    start, fence = _last_unfenced_marker(base, SUMMARY_MARKER)
    if start is not None:
        base = base[:start]
    base = base.rstrip()
    if not base.strip():
        return None
    if fence:
        base += f'\n{fence}'
    return f'{base}\n\n{SUMMARY_SECTION}\n\n{summary.strip()}'


def _ending_public(api, repo, forge):
    from . import publication_providers, publication_text
    if not publication_providers.provider_for(forge).accepts_client(api):
        raise eph.Refused('publication refused: target forge mismatch')
    try:
        return publication_text.public_target(api, repo, forge=forge)
    except publication_text.Refused:
        # No positive private evidence means no report or private trailer.
        return True


def _public_copy(text):
    from .entities_used import public_text
    start, _ = _last_unfenced_marker(text, SUMMARY_MARKER)
    if start is not None:
        text = text[:start].rstrip()
    return public_text(text)


def _without_item_trailer(text, trailer):
    # A forge may add a final newline. Trim only for matching, since a
    # trailing space or line break in the authored prefix can be meaningful.
    end = text.rstrip()
    for suffix in (trailer, trailer.replace('\n', '\r\n')):
        if end.endswith(suffix):
            link = trailer.strip()
            start, _ = _last_unfenced_marker(end, link)
            if start == len(end) - len(link):
                return end[:-len(suffix)]
    return text


def _public_body(rec, head, title):
    """Only a declaration or the tested diff can supply new public prose."""
    _, declared = declared_metadata(rec)
    body = _public_copy(declared or '')
    if body.strip():
        return body
    base = rec.get('worktree_base_sha') or f'{head}^'
    paths = preflight.git(rec['workspace'], 'diff', '--name-only', base, head, '--')
    lines = [title, '', 'Changed files', '']
    footer = 'Tests: see the checks of this pull request'
    remaining = METADATA_BODY_MAX - len((title + footer).encode()) - 64
    for path in paths.splitlines():
        line = f'- `{path}`'
        remaining -= len(line.encode()) + 1
        if remaining < 0:
            lines.append('- …')
            break
        lines.append(line)
    return '\n'.join([*lines, '', footer])


def _sanitize(api, repo, forge, fields, *, public=None):
    """Redact guarded tokens from the job's own metadata instead of refusing it.

    Two finished jobs stayed WIP drafts because their summaries named tracker
    items; the guard refused, the placeholder title stayed, and CI went red.
    Credentials, digests and configured classes are still never published:
    they are replaced, and the redacted text is re-scanned before any write."""
    from . import publication_text
    try:
        if public is None:
            public = publication_text.public_target(api, repo, forge=forge)
        if public:
            fields = [(key, _public_copy(value) if key == 'PR body' else value)
                      for key, value in fields]
        fields, removed = publication_text.redact(
            fields, item_exists=publication_text.item_checker(), public=public)
    except publication_text.Refused as error:
        raise eph.Refused(str(error)) from None
    values = dict(fields)
    title = values.get('PR title')
    if title is not None and not CONVENTIONAL.fullmatch(title):
        raise eph.Refused('PR title is not conventional after redaction')
    return values, public, sorted({kind for _, kind in removed})


def update_metadata(rec, receipt, title, body, *, api, root=None, scope_change=False, outcome=None):
    """Set the job's own PR title and/or body after a verified publication.

    Task jobs may not run `gh pr edit` or `gh api` (exec policy), yet the task
    prompt requires a "Pre-existing failures" section in the PR body and CI
    rejects the WIP title. 15 jobs in three days ended blocked on exactly that
    (aegis-n27d.8.2 M1). The update runs the same gates as finalize(): the
    public-text guard, the item trailer, the head still being the published
    head, and a read-back. It never changes draft state; a DONE ending still
    finalizes.

    An existing PR title is replaced only with scope_change declared and a type
    at least as significant (kept_title); otherwise the title is kept and the
    receipt says why, while the body still updates.

    `outcome`, when given, receives title_kept: True when the PR kept its title,
    False when it carries the requested one. It stays empty when no title was
    asked for and when the update is refused. A title that redaction changed can
    still be kept out (True), but it never gives False: the PR would then carry
    a title nobody asked for."""
    from . import read_only_job, task_publication
    read_only_job.refuse_publication(rec)
    if title is None and body is None:
        return receipt
    if title is not None and not CONVENTIONAL.fullmatch(title):
        raise eph.Refused('PR title must be a conventional type(scope): summary title')
    if body is not None and (not body.strip() or len(body.encode()) > METADATA_BODY_MAX):
        raise eph.Refused('PR body must be nonempty and at most 60000 bytes')
    repo, pr, forge = rec['repo'], receipt['pr'], rec.get('forge', 'github')
    fields = [(name, value) for name, value in (('PR title', title), ('PR body', body)) if value is not None]
    requested = title
    values, public, redacted = _sanitize(api, repo, forge, fields)
    title, body = values.get('PR title'), values.get('PR body')
    patch = {}
    if title is not None:
        patch['title'] = title
    if body is not None:
        try:
            patch['body'] = body + preflight.item_trailer(body, rec['item'], public)
        except preflight.Refused as error:
            raise eph.Refused(str(error)) from None
    path = f'repos/{repo}/pulls/{pr}'

    info = api(path)
    current = task_publication.pr_binding(repo, pr, info, forge=forge)
    if current['head'] != receipt['head'] or current['branch'] != receipt['branch']:
        if not task_publication.advanced_by_own_publish(rec, receipt, current):
            raise eph.Refused('PR head moved after publication; metadata unchanged')
        receipt = {**receipt, 'head': current['head']}

    kept = None

    def settle():
        if outcome is not None and requested is not None and (kept or title == requested):
            outcome['title_kept'] = bool(kept)

    was_draft = _is_draft(info, forge)
    if 'title' in patch:
        wanted = kept_title(info.get('title'), patch['title'], scope_change=scope_change)
        if wanted != patch['title']:
            kept = ('existing PR title kept: a later publication replaces it only with '
                    '--pr-scope-change and a type at least as significant')
            del patch['title']
        else:
            # A retitle without the prefix un-drafts a Forgejo PR; keep it.
            wanted = _draft_title(info, forge, wanted) if was_draft else wanted
            if wanted is None:
                kept = ('existing draft title kept: its draft marker is not one '
                        'publication can carry over')
                del patch['title']
            elif info.get('title') == wanted:
                del patch['title']
            else:
                patch['title'] = wanted
    if not patch:
        settle()
        return {**receipt, 'metadata': [], **({'title_kept': kept} if kept else {})}
    if 'body' in patch:
        patch['body'] = _approved_edit(api, rec, root, pr, patch['body'])
    api(path, patch, method='PATCH')
    info = api(path)
    if task_publication.pr_binding(repo, pr, info, forge=forge) != current:
        raise eph.Refused('PR head moved after publication; metadata unchanged')
    if ('title' in patch and info.get('title') != patch['title']
            or 'body' in patch and (info.get('body') or '').strip() != patch['body'].strip()):
        raise eph.Refused('PR metadata read-back UNKNOWN; inspect the PR before retrying')
    if was_draft and not _still_draft(info, forge):
        raise eph.Refused('PR draft state lost on metadata update; re-draft the PR by hand')
    settle()
    marker = {}
    if 'body' in patch:
        try:
            record_body_set(rec, pr)
        except (OSError, eph.Refused) as error:
            # The body is set; only its protection at the DONE ending is lost.
            marker = {'body_marker_refused': f'{type(error).__name__}: {error}'[:200]}
    return {**receipt, 'metadata': sorted(patch), **marker, **({'redacted': redacted} if redacted else {}),
            **({'title_kept': kept} if kept else {})}


def _approved_edit(api, rec, root, pr, body):
    from . import github_publication
    return github_publication.approved(
        api, rec['repo'], 'pull.edit', f'pulls/{pr}', body,
        forge=providers.for_record(rec).name, job=(root, rec), number=pr)


def finalize(rec, receipt, title, body, *, api, public=None, root=None):
    """Bring an existing job PR to its DONE state: real title/body, not draft.

    GitHub does not re-run checks when a draft is merely undrafted after a stale
    title failed them. The PATCH emits `edited` and markPullRequestReadyForReview
    emits `ready_for_review`; CI workflows must listen on both to see the final title.

    Only the job's own checkpoint placeholder draft is promoted. A draft with a
    real title was parked by someone (_parked) and stays a draft; the receipt
    says so.
    """
    from . import task_publication
    repo, pr, forge = rec['repo'], receipt['pr'], rec.get('forge', 'github')
    path = f'repos/{repo}/pulls/{pr}'

    def bound(info):
        current = task_publication.pr_binding(repo, pr, info, forge=forge)
        if current['head'] != receipt['head'] or current['branch'] != receipt['branch']:
            raise eph.Refused('final publication binding moved; inspect before retrying')
        return info

    info = bound(api(path))
    # A private read before the push can be stale by the time we edit the PR.
    if not public:
        public = _ending_public(api, repo, forge)
    body_kept = None
    current = info.get('body') or ''
    # A private checkpoint can outlive a change in repository visibility.
    trailer = preflight.item_trailer('', rec['item'], public=False)
    existing = current
    if public:
        existing = _without_item_trailer(_public_copy(current), trailer)
    placeholder = existing.strip().replace('\r\n', '\n') in (
        '', trailer.strip(), WIP_BODY, WIP_BODY + trailer)
    append_summary = not public and body_set_on(rec) == pr
    if 'body' not in info or (not placeholder and not append_summary):
        # Omit unchanged prose so a concurrent author edit cannot be rolled back.
        body_kept = 'existing description preserved'
        body = existing if existing != current else None
    elif public:
        body = _public_body(rec, receipt['head'], kept_title(info.get('title'), title))
    fields = [('PR title', title)]
    if not body_kept:
        fields.append(('PR body', body))
    values, _, redacted = _sanitize(api, repo, forge, fields, public=public)
    title, body = values['PR title'], values.get('PR body', body)
    if append_summary and body is not None:
        # The job wrote this body during its run; replacing it with the summary
        # silently lost its install notes and deployment values.
        from . import github_publication
        if providers.provider_for(forge).github_publication and github_publication.installed():
            current = github_publication.without_footer(current, rec['name'])
        composed = kept_body(current, body)
        if composed is not None and len(composed.encode()) > METADATA_BODY_MAX:
            body, body_kept = info.get('body') or '', 'kept as is; the summary would pass the size limit'
        elif composed is not None:
            body, body_kept = composed, f'kept; summary added under {SUMMARY_HEADING!r}'
    try:
        if body is not None:
            body += preflight.item_trailer(body, rec['item'], public)
    except preflight.Refused as error:
        raise eph.Refused(str(error)) from None
    parked = _parked(info, forge)
    # A follow-on job's DONE ending used to rename a feat PR to its own newest
    # subject; the PR keeps the title that already describes it.
    title = kept_title(info.get('title'), title)
    if parked:
        title = _draft_title(info, forge, title) or info.get('title')
    patch = {'body': body} if body is not None else {}
    if info.get('title') != title:
        patch['title'] = title
    if 'body' in patch:
        body = patch['body'] = _approved_edit(api, rec, root, pr, body)
    if patch:
        api(path, patch, method='PATCH')
    if not providers.provider_for(forge).title_drafts and info.get('draft') and not parked:
        node = info.get('node_id')
        if not isinstance(node, str) or not node:
            raise eph.Refused('PR node identity missing; draft state unchanged')
        api('graphql', {'query': 'mutation($id:ID!){markPullRequestReadyForReview('
                                 'input:{pullRequestId:$id}){pullRequest{id isDraft}}}',
                        'variables': {'id': node}})
    info = bound(api(path))
    if (info.get('title') != title or _still_draft(info, forge) != parked
            or 'body' in patch and (info.get('body') or '').strip() != body.strip()):
        raise eph.Refused('final publication read-back UNKNOWN; inspect the PR before retrying')
    # The DONE row replaces the one that recorded the job's own title request.
    # Keep that outcome only for this PR at this head, and only when this ending
    # did not write another title over it.
    from .publication_receipt import same_target
    prior = rec.get('publication') or {}
    if 'title' not in patch and type(prior.get('title_kept')) is bool and same_target(prior, receipt):
        receipt = {**receipt, 'title_kept': prior['title_kept']}
    return {**receipt, 'final': True, **({'redacted': redacted} if redacted else {}),
            **({'body_kept': body_kept} if body_kept else {}),
            **({'draft_kept': 'existing draft kept; a person un-drafts it'} if parked else {})}


def push_branch(rec, head, *, api, git=eph._git, ending_public=None):
    """Push the job's own branch, never opening a PR (aegis-b3d9).

    Unfinished work must not surface as a public pull request: nine draft
    "preserve source progress" PRs from jobs that ended blocked, failed or
    stopped stayed open across five repositories. The branch keeps the work;
    the ending's item comment names it; the next job for the item resumes it.
    The gates a draft had still apply before the push: the item ID, the
    origin's forge identity, and the public-text scan of every new commit
    against fresh main, on every forge. Never force, never main.
    """
    from . import publication_text, read_only_job
    read_only_job.refuse_publication(rec)
    ws = rec.get('workspace')
    if rec.get('job') != 'task' or not ws or not rec.get('repo'):
        raise eph.Refused('branch checkpoint requires a task job with a workspace')
    item = rec.get('item')
    if not isinstance(item, str) or not preflight.BEAD.fullmatch(item):
        raise eph.Refused('checkpoint item must be a concrete work-item ID')
    if preflight.git(ws, 'rev-parse', 'HEAD') != head:
        raise eph.Refused('checkpoint HEAD differs from tested commit')
    try:
        preflight.verify_origin(ws, rec['repo'], api)
        public = ending_public
        if public is None:
            public = publication_text.public_target(api, rec['repo'], forge=rec.get('forge', 'github'))
        preflight.git(ws, 'fetch', '--no-tags', 'origin', 'refs/heads/main')
        fresh = preflight.git(ws, 'rev-parse', 'FETCH_HEAD^{commit}')
        publication_text.commits(lambda *args: preflight.git(ws, *args), fresh, head,
                                 item_exists=publication_text.item_checker(), public=public,
                                 repo=rec['repo'], forge=rec.get('forge', 'github'))
    except (preflight.Refused, publication_text.Refused) as error:
        raise eph.Refused(str(error)) from None
    # Push exactly the scanned commit, never HEAD (aegis-b3d9 review): a commit
    # made after the scan must not reach the public branch.
    # Only this attempt's own verified push counts (aegis-b3d9 review): a
    # receipt left from an earlier push at the same head proves nothing now.
    prior = rec.pop('publication', None)
    branch = f"wt/{rec.get('name')}"
    note = eph.push_stranded_work(rec, git=git, expected=head)
    pushed = rec.get('publication') or {}
    if (not note.startswith('pushed ') or pushed.get('verified') is not True
            or pushed.get('head') != head or pushed.get('branch') != branch):
        rec.pop('publication', None)
        if prior is not None:
            rec['publication'] = prior
        raise eph.Refused(note or 'branch push unverified; inspect before retrying')
    # Record the push the moment it is verified, on every path (checkpoint,
    # done, in-job): if a later PR write fails, the ending and a respawn must
    # name this head, not an older one (aegis-b3d9 review).
    rec['branch_checkpoint'] = {'repo': rec['repo'], 'branch': branch, 'head': head}
    return {'repo': rec['repo'], 'branch': pushed['branch'], 'head': head,
            'verified': True, 'pr': None, 'branch_only': True}


_UNVERIFIED_PR = re.compile(r'unverified:#([1-9][0-9]*)')


def unverified_pr(number):
    """The mark for a PR whose create answered ``number`` but whose read-back failed."""
    return f'unverified:#{int(number)}'


def unverified_number(mark):
    """The PR number in an UNVERIFIED mark, or None."""
    match = _UNVERIFIED_PR.fullmatch(mark) if isinstance(mark, str) else None
    return int(match.group(1)) if match else None


def pending_pr(mark):
    """A PR whose existence is not settled: a lost create reply or an unverified number."""
    return mark == 'unknown' or unverified_number(mark) is not None


def reconcile_resumed_pr(rec, api):
    """Refuse a fresh PR while the resumed job's branch may already have one.

    A job that resumes an earlier job's branch works on its own wt/<job>
    branch, so the create path's same-branch duplicate check cannot see a PR
    the earlier job opened (for example one whose create reply was lost). The
    forge is read for the resumed branch first: a PR found, or an unreadable
    answer, refuses; only a definite "none" lets creation continue."""
    saved = rec.get('resume_branch') or {}
    if not saved:
        return
    for entry in [*resume_lineage(saved), saved]:
        _reconcile_branch(rec, api, entry)


_LINEAGE_MAX = 16


def resume_lineage(saved):
    """Keep the full history or refuse, since a dropped branch could own a PR."""
    lineage = saved.get('lineage', [])
    if not isinstance(lineage, list) or len(lineage) > _LINEAGE_MAX:
        raise eph.Refused('resume lineage is malformed or too long; reconcile by hand before any PR')
    entries = []
    for entry in lineage:
        if isinstance(entry, str):
            entry = {'branch': entry}
        if (not isinstance(entry, dict) or not isinstance(entry.get('branch'), str)
                or not entry['branch'].startswith('wt/') or not entry['branch'][3:]
                or ('pr' in entry and not pending_pr(entry['pr']))):
            raise eph.Refused('resume lineage is malformed; reconcile by hand before any PR')
        entries.append(entry)
    return entries


def _reconcile_branch(rec, api, saved):
    branch = saved['branch']
    try:
        found = preflight.candidate_prs(api, rec['repo'], branch)
    except Exception as error:
        raise eph.Refused(f'resumed branch {branch} PR state UNKNOWN; refusing a second PR') from error
    if found:
        raise eph.Refused(f'resumed branch {branch} already has PR #{found[0]}; '
                          'update that PR instead of opening another')
    number = unverified_number(saved.get('pr'))
    if number is None:
        return
    # The earlier create answered #N but was never read back. A branch listing
    # that does not show it is not proof of absence: read #N itself.
    try:
        info = api(f"repos/{rec['repo']}/pulls/{number}")
    except Exception as error:
        raise eph.Refused(f'resumed branch {branch} PR #{number} UNVERIFIED and unreadable; '
                          'refusing a second PR') from error
    if not isinstance(info, dict) or info.get('state') != 'closed':
        raise eph.Refused(f'resumed branch {branch} already has PR #{number} (UNVERIFIED); '
                          'reconcile that PR instead of opening another')


def publish(rec, head, *, api, git=eph._git, verdict=None, summary='', root=None):
    """Use the existing publication gates, including metadata and remote read-back.

    Only a DONE verdict opens a PR, ready for review with the job's own title.
    Any other ending pushes the job branch and opens nothing; an existing PR
    (a resumed one) keeps its state.
    """
    from . import read_only_job, task_publication
    read_only_job.refuse_publication(rec)
    if rec.get('no_pr') and not rec.get('pr'):
        # --no-pr covered launch only, so a DONE ending of a job told to push
        # its branch and open no PR still opened one. The DONE title gate is
        # skipped too: no PR carries that title, so it cannot refuse the push.
        return push_branch(rec, head, api=api, git=git)
    final = verdict == 'done'
    if final:
        try:
            title, body = final_metadata(rec, head, summary)
        except eph.Refused:
            from .bound_haul import handed_off
            if handed_off(rec):
                # The handoff ends the job, so its worker cannot repair the
                # title. Keep the work on the forge.
                push_branch(rec, head, api=api, git=git)
            raise
    else:
        title, body = WIP_TITLE, WIP_BODY
    public = _ending_public(api, rec['repo'], rec.get('forge', 'github')) if final else None
    if not rec.get('pr') and rec.get('job') == 'task' and rec.get('workspace'):
        rec = task_publication.adopt_pending_pr(rec)
    if not rec.get('pr'):
        if not final:
            return push_branch(rec, head, api=api, git=git)
        # The branch may already be on the forge from an earlier checkpoint at an
        # older head; creation needs the forge branch to be exactly this head.
        push_branch(rec, head, api=api, git=git, ending_public=public)
    # aegis-n27d.8.2 P3 (adopt_pending_pr above): a job that already has its own
    # PR continues on it; the existing-PR path re-proves the branch, head,
    # ancestry and lease against the forge before it pushes.
    if rec.get('pr'):
        receipt = task_publication.publish(rec, head, gh=api, git=git, ending_public=public, root=root)
        return finalize(rec, receipt, title, body, api=api, public=public, root=root) if final else receipt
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
    redacted = []
    from .bound_haul import draft
    as_draft = not final or draft(rec)
    if final:
        if public:
            body = _public_body(rec, head, title)
        values, _, redacted = _sanitize(api, rec['repo'], rec.get('forge', 'github'),
                                        [('PR title', title), ('PR body', body)], public=public)
        title, body = values['PR title'], values['PR body']
    reconcile_resumed_pr(rec, api)
    from . import pr_hold
    options = {'hold': True} if pr_hold.wanted(rec) else {}
    if root and providers.for_record(rec).controller_hold:
        from . import config
        policy, _ = config.load_or_default(Path(root))
        if policy.ephemeral.forge_review_token_ref:
            options['queue_hold'] = True
    if pr_hold.wanted(rec) and rec.get('hold_details'):
        options['hold_details'] = rec['hold_details']
    try:
        result = preflight.run(ws, rec['repo'], 'main', item, body, title, [],
                               create=True, draft=as_draft, api=api, job=(root, rec), hold_paths=True, ending_public=public, **options)
    except Exception as error:
        # The forge may have created the PR and lost only the reply: its
        # existence is UNKNOWN, never absent, until a forge read settles it.
        # A refusal before the create request sent nothing, so no PR exists.
        if rec.get('branch_checkpoint') and getattr(error, 'create_sent', None) is not False:
            rec['branch_checkpoint'] = {**rec['branch_checkpoint'], 'pr': 'unknown'}
        raise
    number = result['number']
    try:
        info = api(f"repos/{rec['repo']}/pulls/{number}")
        binding = task_publication.pr_binding(rec['repo'], number, info,
                                              forge=rec.get('forge', 'github'))
        if binding['head'] != head or binding['branch'] != branch:
            raise eph.Refused('draft publication read-back UNKNOWN')
        policy = result.get('hold_policy')
        if policy and (policy['base'] != info['base'].get('sha')
                       or policy['base_ref'] != info['base'].get('ref')
                       or policy['node_id'] != (info.get('node_id') or info.get('id'))):
            raise eph.Refused('publication hold target changed during read-back')
        if result.get('hold') and providers.for_record(rec).title_drafts:
            result['hold']['draft'] = pr_hold.forgejo_draft(info)
    except Exception as error:
        if (result.get('hold') or {}).get('set') is False:
            error.needs_hold = True
        # The create answered #N, so a PR exists as far as the forge said; only
        # its read-back or binding failed. Keep the number as UNVERIFIED for
        # reconciliation and never fall back to claiming no PR.
        if rec.get('branch_checkpoint'):
            rec['branch_checkpoint'] = {**rec['branch_checkpoint'], 'pr': unverified_pr(number)}
        raise
    receipt = {**binding, 'verified': True, 'url': result['created']}
    if result.get('hold_policy'):
        receipt['hold_policy'] = result['hold_policy']
    if pr_hold.wanted(rec) or result.get('hold'):
        receipt['hold'] = result.get('hold') or {'set': False, 'reason': 'no hold outcome'}
    if redacted:
        receipt['redacted'] = redacted
    if note := record_author(root, rec, result):
        receipt['authorship'] = note
    if final and as_draft:
        receipt['draft'] = True
    return {**receipt, 'final': True} if final else receipt


def record_author(root, rec, result):
    """Declare the job as the author agent of the PR the controller opened for it.

    `st repo pr` records this fact when a job opens its own PR. The ending path
    opened PRs without it, so every review of such a PR found no author agent
    and could never arm auto-merge. Best-effort: the PR exists either way.
    """
    try:
        return preflight.record_authorship(result, root=root, actor=rec['name'],
                                            repo=rec['repo'], loud=True)
    except Exception as error:  # noqa: BLE001 - a missing fact is reported, never fatal
        return preflight.authorship_failure(rec['repo'], result.get('number', '?'),
                                            preflight.authorship_error('author recording', error), loud=True)


def _bound_pr(rec, receipt):
    """The existing PR this job is bound to, or None."""
    from . import task_publication
    if rec.get('pr'):
        return rec['pr']
    if receipt.get('verified') is True and receipt.get('pr'):
        return receipt['pr']
    return task_publication.adopt_pending_pr(rec).get('pr')


def _take_over_hold(root, rec):
    """Make a review's hold on this --hold job's PR the job's own; a line or ""."""
    from . import pr_hold, review_hold
    if not pr_hold.wanted(rec):
        return ''
    try:
        pr = _bound_pr(rec, rec.get('publication') or {})
        return review_hold.take_over(root, rec['repo'], pr) if pr else ''
    except Exception as error:  # noqa: BLE001 - an ending must still record its result
        return f'hold takeover UNKNOWN ({type(error).__name__}); check the hold label after an approve'


def preserve(root, rec, *, api=None, api_context=None, verdict=None, summary='',
             publication_items=None, board_binding=False):
    """One attempt per ending; a refusal remains evidence, never a retry route."""
    if rec.get('read_only'):
        return ''  # Not even the snapshot commit; ephemeral.finish records the ending.
    if (rec.get('job') != 'task' or rec.get('uid_binding') or not rec.get('workspace')
            or not rec.get('repo') or not Path(rec['workspace']).is_dir()):
        return ''
    if rec.get('end_publication'):
        return ''
    outcome = {'state': 'unpublished', 'reason': 'checkpoint interrupted; inspect before retrying'}
    rec['end_publication'] = outcome
    _save(root, rec)
    left = []
    head = None
    from . import pr_hold
    # First, so a refused or failed publication below cannot skip it.
    taken_over = _take_over_hold(root, rec)
    try:
        head = snapshot(rec, left=left)
        if rec.get('publication_refusal'):
            raise eph.Refused(rec['publication_refusal'])
        base = rec.get('worktree_base_sha')
        if base == head and not rec.get('pr'):
            rec['end_publication'] = {'state': 'no-work', 'head': head}
            _save(root, rec)
            return 'end publication: no-work'
        receipt = rec.get('publication') or {}
        from .bound_haul import handed_off
        if handed_off(rec) and not _bound_pr(rec, receipt):
            # The haul is over and no later job owns this branch. A successor
            # could not publish it either: two remaining members would each
            # carry the same commits, and a dependent one waits for them to land.
            verdict = 'done'
        if (receipt.get('verified') is True and receipt.get('head') == head and receipt.get('pr')
                and verdict != 'done'):
            outcome = {'state': 'published', 'head': head, 'pr': receipt['pr']}
        elif verdict != 'done' and (pr := _bound_pr(rec, receipt)):
            # A stopped job bound to an existing PR pushed its wip snapshot onto
            # that PR's branch, which disarmed an approved, armed head. Only the
            # job's own explicit publication or a DONE ending may move a PR head;
            # any other ending keeps the work in the worktree, named here.
            branch = preflight.git(rec['workspace'], 'symbolic-ref', '--short', 'HEAD')
            binding = rec.get('publication_binding') or {}
            if ((rec.get('bound_haul') or {}).get('handoff') == 'yield'
                    and binding.get('repo') == rec['repo'] and binding.get('pr') == pr
                    and binding.get('branch')
                    and binding['branch'] != branch and branch == f"wt/{rec['name']}"):
                # Checkpoint on the job branch without replacing the leased PR receipt.
                checkpoint = dict(rec)
                with (api_context() if api_context else nullcontext(api)) as request:
                    push_branch(checkpoint, head, api=request)
                rec['branch_checkpoint'] = checkpoint['branch_checkpoint']
                outcome = {'state': 'pushed', 'head': head, 'branch': branch, 'pr': pr}
            else:
                outcome = {'state': 'local', 'head': head, 'branch': branch, 'pr': pr,
                           'workspace': rec['workspace']}
            if pr_hold.wanted(rec):
                # Nothing is published, but the pull request must still wait.
                with (api_context() if api_context else nullcontext(api)) as request:
                    outcome['hold'] = pr_hold.hold_existing(
                        request, rec['repo'], pr, forge=rec.get('forge', 'github'),
                        details=rec.get('hold_details'), job=(root, rec))
        else:
            if receipt.get('verified') and receipt.get('pr'):
                rec['pr'] = receipt['pr']
                rec['publication_binding'] = {key: receipt[key] for key in ('repo', 'pr', 'branch', 'head')}
            with (api_context() if api_context else nullcontext(api)) as request:
                receipt = publish(rec, head, api=request, verdict=verdict, summary=summary,
                                  root=root)
            prior = rec.get('publication') or {}
            if prior.get('authorship') and prior.get('pr') == receipt.get('pr'):
                receipt.setdefault('authorship', prior['authorship'])
            rec['publication'] = receipt
            if receipt.get('pr'):
                rec['pr'] = receipt['pr']
                rec['publication_binding'] = {key: receipt[key] for key in ('repo', 'pr', 'branch', 'head')}
                outcome = {'state': 'published', 'head': head, 'pr': receipt['pr']}
            else:
                # Unfinished: the branch is the checkpoint, named in the ending's
                # item comment; no pull request exists for it (aegis-b3d9).
                outcome = {'state': 'pushed', 'head': head, 'branch': receipt['branch']}
                if rec.get('no_pr'):
                    outcome['branch_only'] = True
            if receipt.get('final'):
                outcome['final'] = True
            if receipt.get('draft_kept'):
                outcome['draft_kept'] = True
            if receipt.get('draft'):
                outcome['draft'] = True
            if receipt.get('redacted'):
                outcome['redacted'] = receipt['redacted']
            if receipt.get('hold_policy'):
                outcome['hold_policy'] = receipt['hold_policy']
            if receipt.get('hold'):
                outcome['hold'] = receipt['hold']
        if receipt.get('authorship'):
            outcome['authorship'] = receipt['authorship']
    except Exception as error:  # Ending and retention must survive failed publication.
        outcome['reason'] = f'{type(error).__name__}: {error}'[:300]
        if isinstance(getattr(error, 'candidates', None), dict):
            outcome['candidates'] = error.candidates
        if head and head != rec.get('worktree_base_sha'):
            # Not `head`: readers of the ledger take that key as a pushed commit.
            outcome['local_head'] = head
        if pr_hold.wanted(rec) or getattr(error, 'needs_hold', False):
            outcome.setdefault('hold', {'set': False, 'reason': 'publication failed'})
    retry = rec.get('hold_retry')
    if retry and retry['pr'] == outcome.get('pr') and not (outcome.get('hold') or {}).get('comment_reason'):
        from datetime import datetime, timezone
        outcome['hold'] = {**outcome.get('hold', {'set': True}),
                           'comment_reason': 'hold-v1 comment missing or unverified, retry pending',
                           'pending': {'since': datetime.fromtimestamp(rec['spawned_at'], timezone.utc).isoformat(),
                                       'through': datetime.fromtimestamp(retry['through'], timezone.utc).isoformat()}}
    if left:
        # Reported, never committed: provisioning's block is not the job's source.
        outcome['uncommitted'] = list(left)
    saved = rec.get('branch_checkpoint') or {}
    if outcome['state'] == 'unpublished' and saved.get('head'):
        # This ending's own checkpoint failed; an earlier verified push of the
        # job branch still holds the work (aegis-b3d9). Name it, never a PR.
        outcome['checkpoint'] = dict(saved)
    rec['end_publication'] = outcome
    final = verdict == 'done' and outcome.get('final') is True and outcome['state'] == 'published'
    warning = _save(root, rec, publication_items=(publication_items or {}) if final else None,
                    board_binding=board_binding)
    where = (f" {outcome['branch']} at {outcome['head']}; no PR until done"
             if outcome['state'] == 'pushed' else '')
    if outcome.get('branch_only'):
        where = f" branch only: {outcome['branch']} at {outcome['head']}; no PR (--no-pr)"
    if outcome['state'] == 'pushed' and outcome.get('pr'):
        where = f" {outcome['branch']} at {head}; PR #{outcome['pr']} head unchanged"
    if outcome['state'] == 'local':
        where = (f" {outcome['branch']} at {outcome['head']} kept in the job worktree; "
                 f"PR #{outcome['pr']} head unchanged")
    if 'checkpoint' in outcome:
        number = unverified_number(saved.get('pr'))
        if number is not None:
            pr_note = (f'PR #{number} created but its read-back is UNVERIFIED; '
                       f'reconcile PR #{number} before any new PR')
        elif saved.get('pr') == 'unknown':
            pr_note = 'PR state UNKNOWN (a create reply may have been lost); reconcile before any new PR'
        else:
            pr_note = 'no PR until done'
        where += f"; last pushed checkpoint {saved['branch']} at {saved['head']}; {pr_note}"

    if warning:
        where += '; ' + warning
    if outcome.get('draft_kept'):
        where += '; PR kept as a draft (parked before this job)'
    if outcome.get('draft'):
        where += '; PR opened as a draft (commits of an unfinished haul member)'
    if outcome.get('hold'):
        where += '; ' + pr_hold.line(outcome['hold'])
    if taken_over:
        where += '; ' + taken_over
    if left:
        where += '; left uncommitted (st tooling block only): ' + ', '.join(left)
    return 'end publication: ' + outcome['state'] + where + ('; ' + outcome['reason'] if 'reason' in outcome else '')


def resume(root, rec):
    """Resume the latest earlier job's work for this item and repository.

    A PR it published is adopted (admission revalidates its actual head). A
    branch-only checkpoint (aegis-b3d9: unfinished work opens no PR) is named
    for the new job to fetch and merge; no PR exists to adopt."""
    if rec.get('job') != 'task' or rec.get('pr') or rec.get('uid_binding') or rec.get('read_only'):
        return
    def saved(row):
        pub = row.get('publication') or {}
        if pub.get('verified') is True and type(pub.get('pr')) is int:
            return pub
        branch = row.get('branch_checkpoint') or {}
        if (branch.get('branch') == f"wt/{row.get('name')}"
                and eph._SHA.fullmatch(str(branch.get('head') or ''))):
            return branch
        return None
    previous = [row for row in eph.records(root, include_archive=True,
                                         where=lambda r: r.get('item') == rec.get('item'))
                if row.get('name') != rec['name'] and row.get('item') == rec.get('item')
                and row.get('repo') == rec.get('repo') and row.get('forge') == rec.get('forge')
                and row.get('result') and saved(row)]
    if previous:
        latest = max(previous, key=lambda row: row.get('spawned_at', 0))
        pub = saved(latest)
        rec['resumed_from'] = latest['name']
        if type(pub.get('pr')) is int:
            rec['pr'] = pub['pr']
        else:
            rec['resume_branch'] = {'branch': pub['branch'], 'head': pub['head']}
            prior = latest.get('resume_branch')
            if prior:
                # A branch listing can miss a PR whose number was returned before
                # read-back failed. Keep that evidence across intermediate jobs.
                entry = {key: prior[key] for key in ('branch', 'pr') if key in prior}
                lineage = [*resume_lineage(prior), entry]
                rec['resume_branch']['lineage'] = resume_lineage({'lineage': lineage})
            if pending_pr(pub.get('pr')):
                rec['resume_branch']['pr'] = pub['pr']
