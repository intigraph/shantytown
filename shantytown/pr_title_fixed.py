"""Recognise a CI failure on PR metadata that the PR has since fixed.

#1419 went red at 04:31Z because "Conventional squash title" ran against the
title the PR had before it was retitled. Editing the title does not re-run the
step, so the head stayed red with a passing title, and the only repair the
drain knew was a code job that had nothing to change.

Rerunning the failed job does not help: a rerun replays the ORIGINAL event
payload, title included, so it fails again on the old title (measured on
#1419), and each attempt gets a new job id, so "rerun once per job" looped.
Only a new edited/synchronize event carries the current title. The drain
therefore recruits nothing and tells the owner once that the next such event
clears it.
"""
from __future__ import annotations

import re

# Keep in step with scripts/check-pr-title.py: tests/test_pr_title_fixed.py
# feeds both the same titles. The script runs before the package is installed
# in CI, so it cannot import this module.
TYPES = ('feat', 'fix', 'perf', 'refactor', 'docs', 'test', 'chore', 'ci', 'build')
TITLE = re.compile(r'(' + '|'.join(TYPES) + r')(\([^()\s][^()\r\n]*\))?!?: [^\s].*')
TRACKER_ID = re.compile(r'(?<![\w-])(?:aegis|hq|gassy|qp)-[a-z0-9]{3,}(?:\.[0-9]+)*(?![\w-]|\.[A-Za-z0-9])')


def title_ok(title) -> bool:
    return (isinstance(title, str) and '\n' not in title and '\r' not in title
            and TITLE.fullmatch(title) is not None and not TRACKER_ID.search(title))


# Workflow steps that read only PR metadata, and the local rule each applies.
METADATA_STEPS = {'Conventional squash title': lambda info: title_ok(info.get('title'))}


def title_only(ev: dict, info: dict, api) -> tuple[list[int], str]:
    """(failed job ids, why not) for a ci-red event on GitHub.

    Ids only when every failing check is an Actions job at this head whose
    failed steps are all metadata steps that the PR's CURRENT metadata passes.
    Anything else, including a read that cannot prove it, is ([], reason): the
    caller recruits the usual repair, as before this check existed."""
    failing = ev.get('failing') or []
    if (ev.get('reason') != 'ci-red' or ev.get('forge', 'github') != 'github' or not failing
            or any(not str(name).startswith('check:') for name in failing)):
        return [], 'not a check-run failure'
    head, repo = ev['head'], ev['repo']
    checks = api(f'repos/{repo}/commits/{head}/check-runs?filter=latest&per_page=100')
    runs = checks.get('check_runs') if isinstance(checks, dict) else None
    if not isinstance(runs, list) or checks.get('total_count') != len(runs) or len(runs) > 100:
        return [], 'latest-check coverage unproved'
    ids = []
    for name in sorted({str(n)[len('check:'):] for n in failing}):
        matches = [r for r in runs if isinstance(r, dict) and r.get('name') == name
                   and r.get('head_sha') == head and r.get('status') == 'completed']
        if len(matches) != 1 or type(matches[0].get('id')) is not int:
            return [], f'check {name!r} is not one completed run at this head'
        job = api(f"repos/{repo}/actions/jobs/{matches[0]['id']}")
        steps = job.get('steps') if isinstance(job, dict) else None
        if (not isinstance(steps, list) or job.get('head_sha') != head
                or job.get('conclusion') != 'failure'):
            return [], f'check {name!r} is not a failed Actions job at this head'
        failed = {s.get('name') for s in steps if isinstance(s, dict)
                  and s.get('conclusion') in ('failure', 'timed_out', 'cancelled')}
        if not failed or not failed <= METADATA_STEPS.keys():
            return [], f'check {name!r} failed outside metadata steps'
        if not all(METADATA_STEPS[step](info) for step in failed):
            return [], f'check {name!r}: the current PR metadata still fails its rule'
        ids.append(matches[0]['id'])
    return ids, ''
