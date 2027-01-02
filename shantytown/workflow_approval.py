"""Attended, exact-head approval for changes under .github/."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from types import SimpleNamespace
from urllib.parse import quote

from . import ephemeral as eph, github_publication, pr_auto_merge as auto, pr_events, queue_jump
from .actor_identity import IdentityError
from .recruiter import check_checks


def target(value, head):
    match = re.fullmatch(r'([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)', value or '')
    if not match or not re.fullmatch(r'[0-9a-f]{40}', head or ''):
        raise eph.Refused('approval requires OWNER/REPO#NUMBER and a full --head SHA')
    return match[1], int(match[2])


def workflow_files(repo, pr, info, gh, *, require=True):
    count = info.get('changed_files')
    if type(count) is not int or not 1 <= count <= 3000:
        raise eph.Refused('changed-file inventory is unproved')
    files = []
    for page in range(1, (count + 99) // 100 + 1):
        batch = gh(f'repos/{repo}/pulls/{pr}/files?per_page=100&page={page}')
        if not isinstance(batch, list) or len(batch) != min(100, count - len(files)):
            raise eph.Refused('changed-file inventory is incomplete')
        files.extend(batch)
    names = set()
    touched = False
    for file in files:
        if not isinstance(file, dict):
            raise eph.Refused('changed-file inventory is malformed')
        name, previous = file.get('filename'), file.get('previous_filename')
        if (not isinstance(name, str) or not name or name in names
                or file.get('status') not in {'added', 'modified', 'removed', 'renamed', 'copied', 'changed', 'unchanged'}
                or file.get('status') == 'renamed' and not previous):
            raise eph.Refused('changed-file inventory is malformed')
        names.add(name)
        for path in (name, previous):
            if path is None:
                continue
            if not isinstance(path, str) or not path or path.startswith('/') or '..' in path.split('/'):
                raise eph.Refused('changed-file path is malformed')
            touched |= path.startswith('.github/')
    if require and not touched:
        raise eph.Refused('PR does not touch .github/; use ordinary lifecycle admission')
    return touched


def ready(repo, pr, head, *, gh, verdict):
    """Shared exact-head evidence for marking and attended admission."""
    path = f'repos/{repo}/pulls/{pr}'
    info = gh(path)
    node, branch = info.get('node_id'), (info.get('base') or {}).get('ref')
    if (info.get('number') != pr or not isinstance(node, str) or not node
            or not isinstance(branch, str) or not branch
            or ((info.get('head') or {}).get('repo') or {}).get('full_name') != repo
            or ((info.get('base') or {}).get('repo') or {}).get('full_name') != repo):
        raise eph.Refused('PR identity or repository binding is unproved')
    decision = verdict(repo, pr, node, head)
    if (not isinstance(decision, dict) or decision.get('approved') is not True
            or decision.get('author_agent_unknown') is not False
            or not isinstance(decision.get('approvals'), list) or not decision['approvals']
            or not isinstance(decision.get('blocking'), list)):
        refusal = (auto.ReviewRequired if isinstance(decision, dict)
                   and decision.get('approved') is False
                   and decision.get('blocking') == []
                   and isinstance(decision.get('approvals'), list) else eph.Refused)
        raise refusal('exact-head non-author review job is not satisfied')
    reviews = gh(path + '/reviews?per_page=100')
    if not isinstance(reviews, list) or len(reviews) >= 100:
        raise eph.Refused('review inventory is incomplete')
    comments = eph.pr_comments(gh, repo, pr)
    if why := eph.auto_merge_gate(head, info, reviews, decision, 'non-author', repo=repo,
                                  comments=comments):
        raise eph.Refused(why)
    workflow_files(repo, pr, info, gh)
    base = quote(branch, safe='')
    rules = gh(f'repos/{repo}/rules/branches/{base}')
    if (not isinstance(rules, list) or len(rules) >= 100
            or any(not isinstance(rule, dict) for rule in rules)
            or not any(rule.get('type') == 'merge_queue' for rule in rules)):
        raise eph.Refused('native merge queue policy is unproved')
    required = gh(f'repos/{repo}/branches/{base}/protection/required_status_checks')
    if (not isinstance(required, dict)
            or not (required.get('contexts') or required.get('checks'))):
        raise eph.Refused('required-check inventory is empty or unproved')
    runs = gh(f'repos/{repo}/commits/{head}/check-runs?per_page=100')
    statuses = gh(f'repos/{repo}/commits/{head}/status?per_page=100')
    try:
        check_checks(SimpleNamespace(head=head), runs, statuses, required)
        for rule in rules:
            if rule.get('type') == 'required_status_checks':
                specs = (rule.get('parameters') or {}).get('required_status_checks')
                if not isinstance(specs, list) or not specs:
                    raise IdentityError('ruleset required checks are unproved')
                check_checks(SimpleNamespace(head=head), runs, statuses, {
                    'contexts': [s['context'] for s in specs],
                    'checks': [{'context': s['context'], 'app_id': s.get('integration_id')} for s in specs]})
    except (IdentityError, KeyError, TypeError) as error:
        raise eph.Refused(str(error)) from error
    current = gh(path)
    if (current.get('node_id') != node or current.get('number') != pr
            or current.get('base') != info.get('base')
            or current.get('head') != info.get('head')
            or current.get('labels') != info.get('labels')
            or current.get('state') != 'open' or current.get('draft') is not False):
        raise eph.Refused('PR head/base/hold changed during approval')
    return info, node, branch


def _send_comment(run, repo, pr, body):
    return run(['gh', 'api', f'repos/{repo}/issues/{pr}/comments', '--input', '-'],
               input=json.dumps({'body': body}), capture_output=True, text=True, timeout=60)


def approve(root, value, head, *, actor, role_of, gh, verdict,
            run=subprocess.run, dry_run=False, identity_mode="verified"):
    """The CLI resolves identity; this lane always requires a named manager."""
    if identity_mode not in {"verified", "compat-unverified"}:
        raise eph.Refused("workflow approval identity mode is unproved")
    eph.authority(actor, role_of, require_verified=True, admit=eph.JOB_MANAGERS)
    repo, pr = target(value, head)
    ledger = eph.ledger_dir(root) / 'workflow-approvals.jsonl'
    # Share the ordinary admission lock so simultaneous approvals reconcile.
    with queue_jump.lock(root, repo):
        records = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []
        prior = [r for r in records if r.get('repo') == repo and r.get('pr') == pr and r.get('head') == head]
        if not any(r['outcome'] in ('commenting', 'commented') for r in prior):
            # Only a replay needs no new notice. Anything else would arm a merge
            # that this host could then never announce.
            github_publication.require_policy(identity_mode)
        _, node, branch = ready(repo, pr, head, gh=gh, verdict=verdict)
        def record(outcome, **fields):
            with ledger.open('a') as stream:
                stream.write(json.dumps(dict(repo=repo, pr=pr, head=head, actor=actor,
                                            at=time.time(), outcome=outcome, identity_mode=identity_mode, **fields)) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        def observe():
            return auto.observe(repo, pr, head, run=run, node_id=node, branch=branch)
        state, receipt = observe()
        # Keep caller assurance visible in both the returned and lifecycle receipts.
        receipt = f'{receipt}; identity_mode={identity_mode}'
        if prior and state not in {'enqueued', 'auto-merge', 'merged'}:
            raise eph.Refused('previous approval exists; admission is now unproved; no retry')
        if dry_run:
            return 'dry-run', f'would approve workflow change at {head}; identity_mode={identity_mode}'
        if any(r['outcome'] == 'commented' for r in prior):
            return state, receipt
        if any(r['outcome'] == 'commenting' for r in prior):
            raise eph.Refused('approval armed; previous public comment delivery unproved; no retry')
        # A refused notice must leave admission untouched and safe to retry.
        approval = ('approved (unverified caller identity)' if identity_mode == 'compat-unverified'
                    else 'approved')
        body = github_publication.comment(
            gh, repo, pr, f'workflow change {approval} for the merge queue at {head}', claimed=actor)
        if not prior:
            # Persist intent before the effect; an uncertain reply never grants a retry.
            record('approving')
            state, receipt = auto._enable(repo, pr, head, read_back=observe, run=run, dry_run=False)
            receipt = f'{receipt}; identity_mode={identity_mode}'
        if not any(r['outcome'] == 'armed' for r in prior):
            record('armed', state=state, receipt=receipt)
        event = dict(event_id=pr_events.event_id(repo, pr, head, 'auto-merge'),
                     repo=repo, pr=pr, head=head, job='auto-merge', item=None)
        pr_events.settle(root, event, 'admitted', time.time(), receipt)
        record('commenting')
        comment = _send_comment(run, repo, pr, body)
        if comment.returncode:
            raise eph.Refused('approval armed and recorded; public comment delivery unproved')
        record('commented')
        return state, receipt


def awaiting(root, repo, pr, head, *, gh, verdict, run=subprocess.run, dry_run=False):
    """Record one attended-approval marker per head; never enqueue here."""
    if root is None:
        raise eph.Refused('workflow definition change requires a lifecycle ledger and lead approval')
    ledger = eph.ledger_dir(root) / 'workflow-awaiting.jsonl'
    with queue_jump.lock(root, repo):
        _, node, branch = ready(repo, pr, head, gh=gh, verdict=verdict)
        approvals = eph.ledger_dir(root) / 'workflow-approvals.jsonl'
        approved = [json.loads(line) for line in approvals.read_text().splitlines()] if approvals.exists() else []
        if any((r.get('repo'), r.get('pr'), r.get('head')) == (repo, pr, head) for r in approved):
            state, receipt = auto.observe(repo, pr, head, run=run, node_id=node, branch=branch)
            if state not in {'enqueued', 'auto-merge', 'merged'}:
                raise eph.Refused('previous workflow approval admission is unproved; no automatic arm')
            return state, receipt
        receipt = f'workflow change awaiting lead approval at {head}'
        if dry_run:
            return 'dry-run', 'would mark ' + receipt
        records = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []
        prior = [r for r in records if (r.get('repo'), r.get('pr'), r.get('head')) == (repo, pr, head)]
        if not any(r.get('outcome') == 'commented' for r in prior):
            if prior:
                raise eph.Refused('awaiting-approval comment delivery unproved; no retry')
            def record(outcome):
                with ledger.open('a') as stream:
                    stream.write(json.dumps(dict(repo=repo, pr=pr, head=head,
                        classification='workflow-change', at=time.time(), outcome=outcome)) + '\n')
                    stream.flush()
                    os.fsync(stream.fileno())
            body = github_publication.comment(gh, repo, pr, receipt)
            # A lost comment reply must not produce another public comment.
            record('commenting')
            result = _send_comment(run, repo, pr, body)
            if result.returncode:
                raise eph.Refused('awaiting-approval comment delivery unproved; no retry')
            record('commented')
        event = dict(event_id=pr_events.event_id(repo, pr, head, 'auto-merge'),
                     repo=repo, pr=pr, head=head, job='auto-merge', item=None)
        pr_events.settle(root, event, 'awaiting-lead-approval', time.time(), receipt)
        return 'awaiting-lead-approval', receipt
