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

from . import publication_providers as providers
import os
import re
import sys

# Keep in step with scripts/check-pr-title.py: tests/test_pr_title_fixed.py
# feeds both the same titles. The script runs before the package is installed
# in CI, so it cannot import this module.
TYPES = ('feat', 'fix', 'perf', 'refactor', 'docs', 'test', 'chore', 'ci', 'build')
TITLE = re.compile(r'(' + '|'.join(TYPES) + r')(\([^()\s][^()\r\n]*\))?!?: [^\s].*')
TRACKER_PREFIXES_ENV = 'SHANTY_TRACKER_ID_PREFIXES'
# In force whenever the setting gives no usable list, so that a missing or
# mistyped setting never means "no tracker check".
BUILTIN_TRACKER_PREFIXES = ('aegis', 'hq', 'gassy', 'qp')
_PREFIX = re.compile(r'[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*')


def tracker_prefixes(raw):
    """(prefixes, problem): problem is None when `raw` was a usable list."""
    prefixes = tuple((raw or '').replace(',', ' ').split())
    if prefixes and all(_PREFIX.fullmatch(prefix) for prefix in prefixes):
        return prefixes, None
    return BUILTIN_TRACKER_PREFIXES, 'is not a list of lowercase prefixes' if prefixes else 'is not set'


def tracker_notice(problem):
    return f'{TRACKER_PREFIXES_ENV} {problem}; the built-in tracker prefix list is in force'


def has_tracker_id(title, prefixes):
    return re.search(r'(?<![\w-])(?:' + '|'.join(prefixes)
                     + r')-[a-z0-9]{3,}(?:\.[0-9]+)*(?![\w-]|\.[A-Za-z0-9])', title) is not None


_notice_given = False


def _prefixes():
    global _notice_given
    from .deployment import deployment_default
    prefixes, problem = tracker_prefixes(
        deployment_default(os.environ.get('SHANTY_ROOT'), TRACKER_PREFIXES_ENV))
    if problem and not _notice_given:
        _notice_given = True
        print('st: ' + tracker_notice(problem), file=sys.stderr)
    return prefixes


def title_ok(title) -> bool:
    return (isinstance(title, str) and '\n' not in title and '\r' not in title
            and TITLE.fullmatch(title) is not None and not has_tracker_id(title, _prefixes()))


# Workflow steps that read only PR metadata, and the local rule each applies.
METADATA_STEPS = {'Conventional squash title': lambda info: title_ok(info.get('title'))}


def title_only(ev: dict, info: dict, api) -> tuple[list[int], str]:
    """(failed job ids, why not) for a ci-red event on GitHub.

    Ids only when every failing check is an Actions job at this head whose
    failed steps are all metadata steps that the PR's CURRENT metadata passes.
    Anything else, including a read that cannot prove it, is ([], reason): the
    caller recruits the usual repair, as before this check existed."""
    ids, why, _proved = _classify(ev, info, api)
    return ids, why


def still_title_only(ev: dict, info: dict, api) -> tuple[bool | None, str]:
    """Whether a head settled as title-only still is, read from its latest runs.

    The settlement is keyed by the failing check NAMES, not run ids, and the
    title step runs first in the test matrix, so the tests behind it were
    skipped. When the next edited/synchronize run fails a real test in the same
    jobs, discovery emits the same event id; a permanent settlement left that
    head red with no fixer, the #1419 deadlock again (review of #1426).
    True: still title-only. False: the latest runs fail outside metadata
    steps, or the current title fails again, so the usual repair is due.
    None: the reads prove neither; the settlement stands until they do."""
    ids, why, proved = _classify(ev, info, api)
    if ids:
        return True, ''
    return (False if proved else None), why


def _classify(ev: dict, info: dict, api) -> tuple[list[int], str, bool]:
    """(ids, why not, whether the runs read PROVE it is not title-only)."""
    failing = ev.get('failing') or []
    if (ev.get('reason') != 'ci-red' or not providers.for_record(ev).title_recheck or not failing
            or any(not str(name).startswith('check:') for name in failing)):
        return [], 'not a check-run failure', False
    head, repo = ev['head'], ev['repo']
    checks = api(f'repos/{repo}/commits/{head}/check-runs?filter=latest&per_page=100')
    runs = checks.get('check_runs') if isinstance(checks, dict) else None
    if not isinstance(runs, list) or checks.get('total_count') != len(runs) or len(runs) > 100:
        return [], 'latest-check coverage unproved', False
    ids = []
    for name in sorted({str(n)[len('check:'):] for n in failing}):
        matches = [r for r in runs if isinstance(r, dict) and r.get('name') == name
                   and r.get('head_sha') == head and r.get('status') == 'completed']
        if len(matches) != 1 or type(matches[0].get('id')) is not int:
            return [], f'check {name!r} is not one completed run at this head', False
        job = api(f"repos/{repo}/actions/jobs/{matches[0]['id']}")
        steps = job.get('steps') if isinstance(job, dict) else None
        if (not isinstance(steps, list) or job.get('head_sha') != head
                or job.get('conclusion') != 'failure'):
            return [], f'check {name!r} is not a failed Actions job at this head', False
        failed = {s.get('name') for s in steps if isinstance(s, dict)
                  and s.get('conclusion') in ('failure', 'timed_out', 'cancelled')}
        if not failed:
            return [], f'check {name!r} names no failed step', False
        if not failed <= METADATA_STEPS.keys():
            return [], f'check {name!r} failed outside metadata steps', True
        if not all(METADATA_STEPS[step](info) for step in failed):
            return [], f'check {name!r}: the current PR metadata still fails its rule', True
        ids.append(matches[0]['id'])
    return ids, '', False
