"""Forge-aware lifecycle reads and one-shot native landing."""
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

from . import ephemeral as eph
from .pr_preflight import ForgejoAPI
from .deployment_values import forge_value


def api(rec, github, *, environ=None):
    if rec.get('forge', 'github') == 'github':
        return github
    if rec.get('forge') != 'forgejo':
        raise eph.Refused('unknown job forge')
    env = os.environ if environ is None else environ
    host = urlsplit(forge_value('URL', env)).hostname
    if not host:
        raise eph.Refused('forge lifecycle requires SHANTY_FORGE_URL')
    return ForgejoAPI(host, environ=env)


# Forgejo spells GitHub's CHANGES_REQUESTED as REQUEST_CHANGES.
_REVIEW_STATE = {'APPROVED': 'APPROVED', 'REQUEST_CHANGES': 'CHANGES_REQUESTED'}
_PAGE = 50


def _complete(rows, what):
    if not isinstance(rows, list) or len(rows) >= _PAGE or any(not isinstance(r, dict) for r in rows):
        raise eph.Refused(f'forge landing: complete {what} history is unproved')
    return rows


def outstanding_change_request(repo, pr, head, request):
    """The st review veto (ruling B, shared with the GitHub gate) on Forgejo.

    Reuses eph.review_verdicts and eph.outstanding_change_request unchanged.
    Forgejo comments carry no author association, so an APPROVE comment cannot
    be proved inside and clears nothing; a REQUEST CHANGES comment still
    blocks. Signed-verdict history is a GitHub-path read and is not consulted.
    """
    reviews = _complete(request(f'repos/{repo}/pulls/{pr}/reviews?limit={_PAGE}'), 'review')
    comments = _complete(request(f'repos/{repo}/issues/{pr}/comments?limit={_PAGE}'), 'comment')
    github_reviews = [dict(state=_REVIEW_STATE.get(r.get('state')), commit_id=r.get('commit_id'),
                           submitted_at=r.get('submitted_at'), user=r.get('user'))
                      for r in reviews if not r.get('dismissed')]
    change_comments = [dict(body=c.get('body'), created_at=c.get('created_at'),
                            author_association='MEMBER')
                       for c in comments
                       if (c.get('body') or '').lstrip().upper().startswith('REQUEST CHANGES')]
    return eph.outstanding_change_request(
        head, eph.review_verdicts(github_reviews, change_comments))


def land(repo, pr, head, *, dry_run=False, request=None, run=subprocess.run):
    """The native helper owns CI, review, holds and serialized landing policy."""
    request = request or api({'forge': 'forgejo'}, None)
    if not eph._REPO.fullmatch(repo) or type(pr) is not int or pr < 1 or not eph._SHA.fullmatch(head):
        raise eph.Refused('invalid forge landing identity')
    info = request(f'repos/{repo}/pulls/{pr}')
    if (info.get('number') != pr or info.get('state') != 'open' or info.get('merged')
            or info.get('draft') or (info.get('head') or {}).get('sha') != head
            or any((info.get(side, {}).get('repo') or {}).get('full_name') != repo
                   for side in ('head', 'base'))
            or {x.get('name') for x in info.get('labels', [])} & {'hold', 'do-not-merge'}):
        raise eph.Refused('forge landing PR/head/hold binding unproved')
    status = request(f'repos/{repo}/commits/{head}/status')
    if status.get('sha') != head or status.get('state') != 'success' or not status.get('statuses'):
        raise eph.Refused('forge combined status is not complete green')
    standing = outstanding_change_request(repo, pr, head, request)
    if standing:
        raise eph.Refused(f'forge landing refused: {standing}')
    helper = Path.home() / '.local/share/aegis-exec-src/scripts/pr-risk.py'
    # Read-only deployment copies do not carry an executable bit.
    argv = [sys.executable, str(helper), 'merge', '--forge', 'forgejo', '--repo', repo,
            '--pr', str(pr), '--expected-head', head]
    if dry_run:
        # The drain admits only dry-run among preview states; any other name
        # made every Forgejo landing preview look like a refusal.
        return 'dry-run', f'would land forge {repo}#{pr}@{head} through pr-risk'
    result = run([*argv, '--execute'], capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise eph.Refused('forge native landing refused or UNKNOWN; inspect helper result')
    fresh = request(f'repos/{repo}/pulls/{pr}')
    if (fresh.get('number') != pr or not fresh.get('merged')
            or (fresh.get('head') or {}).get('sha') != head
            or any((fresh.get(side, {}).get('repo') or {}).get('full_name') != repo
                   for side in ('head', 'base'))):
        raise eph.Refused('forge merge acknowledgement UNKNOWN; no retry')
    return 'merged', f'forge {repo}#{pr} merged at pinned head {head}; exact-main CI remains a handoff'
