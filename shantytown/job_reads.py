"""Controller-built PR and main-red reads; never accept API paths."""
from . import publication_providers as providers
import re
import subprocess

from . import ephemeral as eph

CI_REQUEST_BYTES = 1024 * 1024
CI_TOTAL_BYTES = 4 * CI_REQUEST_BYTES
CI_REQUEST_SECONDS = 15
CI_PAGE_SIZE = 100
CI_MAX_PAGES = 3
FORGE_TASK_MAX_PAGES = 100
CI_RETRY_DELAYS = (1, 3)
CI_STDERR_BYTES = 2048
CI_SUCCESS_JOB_LIMIT = 50

KINDS = ('pr', 'pr-comments', 'review-comments', 'reviews', 'commit', 'ci-runs', 'ci-run', 'ci-log', 'pr-diff', 'pr-commits', 'pr-status', 'pr-delta')


def get(path):
    result = subprocess.run(['gh', 'api', '--method', 'GET', path],
                            capture_output=True, text=True, timeout=60)
    if result.returncode:
        # Do not relay transport diagnostics, which can include credentials.
        raise eph.Refused('job read failed; response UNKNOWN')
    return result.stdout


def main_red_binding(rec):
    """Validate the producer wire event, rather than trusting a reason label."""
    import json
    from . import pr_events as pe
    if not rec or 'pr' not in rec or rec['pr'] is not None or 'main_red_event' not in rec:
        return None
    try:
        event = pe.parse(json.dumps(rec['main_red_event']))
    except (ValueError, TypeError):
        return None
    if (not pe.is_main_red(event) or event['repo'] != rec.get('repo')
            or event['head'] != rec.get('head')):
        return None
    return event


def main_red_run(run, repo, head, branch):
    return (run.get('head_sha') == head
            and (run.get('repository') or {}).get('full_name') == repo
            and (run.get('head_repository') or {}).get('full_name') == repo
            and run.get('event') == 'push' and run.get('head_branch') == branch)


def pr_run(run, repo, pr, head, branch):
    """Push CI has no PR association; prove its exact PR branch as well as SHA."""
    if (not isinstance(run, dict) or run.get('head_sha') != head
            or (run.get('repository') or {}).get('full_name') != repo
            or (run.get('head_repository') or {}).get('full_name') != repo):
        return False
    associations = run.get('pull_requests')
    if not isinstance(associations, list):
        return False
    if associations:
        return any(isinstance(row, dict) and row.get('number') == pr for row in associations)
    # Empty association alone proves nothing: another branch can share this SHA.
    return (run.get('event') == 'push' and isinstance(branch, str) and bool(branch)
            and run.get('head_branch') == branch)


def github_review_ci(rec, kind):
    """A GitHub review job may run the one CI read, so its verdict uses the same
    superseded-run rule as every other reader instead of `gh pr checks` by hand."""
    provider = providers.lookup(rec.get('forge', providers.DEFAULT))
    return (kind == 'ci-runs' and rec.get('job') == 'review'
            and provider is not None and provider.review_ci and not rec.get('uid_binding'))


def read(rec, kind, identifier=None, *, request=get, root=None, counted=None):
    """Bind every request to fresh forge evidence, including the CI job's run."""
    import json
    provider = providers.lookup((rec or {}).get("forge", "github"))
    event = main_red_binding(rec)
    review_read = rec and eph.attended_review(rec) and (
        provider and provider.bound_review or kind in ('pr-delta', 'pr-status'))
    if (not rec or not (eph.source_job(rec) or review_read or github_review_ci(rec, kind)) or rec.get('uid_binding')
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', str(rec.get('repo', '')))
            or not (event or type(rec.get('pr')) is int and rec['pr'] >= 1)):
        raise eph.Refused('read requires a live attended source job bound to its own PR')
    if kind not in KINDS:
        raise eph.Refused('unknown job read kind')
    if event and kind not in ('ci-runs', 'ci-run', 'ci-log', 'commit'):
        raise eph.Refused('no PR on a main-red binding')
    if kind in ('ci-log', 'ci-run'):
        if not re.fullmatch(r'[1-9][0-9]*', identifier or ''):
            raise eph.Refused(f'{kind} requires a numeric id')
    elif kind in ('commit', 'ci-runs'):
        if not eph._SHA.fullmatch(identifier or ''):
            raise eph.Refused(f'{kind} requires a full main-red head SHA' if event else
                              f'{kind} requires a full PR head SHA')
    elif kind == 'pr-delta':
        if not re.fullmatch(r'[0-9a-f]{40}\.\.[0-9a-f]{40}(?::[1-9][0-9]{0,5})?', identifier or ''):
            raise eph.Refused('pr-delta requires full OLD_SHA..NEW_SHA')
    elif identifier is not None:
        raise eph.Refused('this read takes no identifier')
    if not provider:
        raise eph.Refused('unknown job forge')
    if provider.job_token:
        if event:
            raise eph.Refused('forge action-run identity is not admitted')
        if request is get:
            from .forge_lifecycle import api
            forge = api(rec, None)
            counted = forge

            def request(path):
                return forge(path, raw=True) if path.endswith('.diff') else json.dumps(forge(path))
    if kind == 'ci-runs' and not provider.combined_status:
        transport = bounded_get if request is get else request
        budget = CI_TOTAL_BYTES

        def request(path):
            nonlocal budget
            raw = project_metadata(path, transport(path))
            size = len(raw.encode('utf-8'))
            if size > CI_REQUEST_BYTES:
                raise eph.Refused('CI discovery transport byte bound exhausted; response UNKNOWN')
            budget -= size
            if budget < 0:
                raise eph.Refused('CI discovery byte bound exhausted; response UNKNOWN')
            return raw
    repo, pr = rec['repo'], rec['pr']
    prefix = f'repos/{repo}'
    if event:
        head = {'sha': rec['head']}
    else:
        body = request(f'{prefix}/pulls/{pr}')
        info = json.loads(body)
        head = info.get('head') or {}
        if (info.get('number') != pr or (info.get('base', {}).get('repo') or {}).get('full_name') != repo
                or (head.get('repo') or {}).get('full_name') != repo
                or not eph._SHA.fullmatch(head.get('sha') or '')):
            raise eph.Refused('PR repository/head binding is unproved; forks are not admitted')
        if rec.get('pr_from_receipt') and head.get('ref') != (rec.get('publication_binding') or {}).get('branch'):
            # A PR number adopted from the job's own receipt must still be on
            # the job's own branch at the forge.
            raise eph.Refused('PR head ref is not this job\'s own published branch')
    if provider.combined_status and kind in ('ci-run', 'ci-log'):
        return forge_ci(rec, kind, identifier, head, request, root=root)
    if kind == 'ci-runs':
        if identifier != head['sha']:
            raise eph.Refused('CI discovery is not the main-red head' if event else
                              'CI discovery is not the current job PR head')
        if provider.combined_status:
            from .forge_lifecycle import commit_status
            status = commit_status(repo, identifier, counted)
            fresh = json.loads(request(f'{prefix}/pulls/{pr}'))
            if (fresh.get("head") != head
                    or (fresh.get("base", {}).get("repo") or {}).get("full_name") != repo):
                raise eph.Refused("PR head moved during forge status read")
            return json.dumps(status)
        return discover(prefix, repo, pr, identifier, request, branch=event['branch'] if event else None,
                        pr_branch=head.get('ref') if not event else None)
    if kind == 'pr':
        return body
    if kind == 'pr-delta':
        from .review_delta import compare
        heads, _, part = identifier.partition(':')
        return compare(rec, info, *heads.split('..'), root=root, part=int(part or 0))
    if kind == 'pr-status':
        return pr_status(rec, info, request, counted)
    if kind in ('pr-diff', 'pr-commits'):
        if not provider.bound_review:
            raise eph.Refused('native PR evidence requires a self-hosted forge job')
        path = {'pr-diff': f'{prefix}/pulls/{pr}.diff',
                'pr-commits': f'{prefix}/pulls/{pr}/commits?limit=100'}[kind]
        return request(path)
    if kind == 'commit':
        if identifier != head['sha']:
            raise eph.Refused('commit is not the main-red head' if event else
                              'commit is not the current job PR head')
        endpoint = provider.commit_endpoint
        path = f'{prefix}/{endpoint}/{identifier}'
    elif kind == 'ci-run':
        # The run's job list (to find a job id for ci-log), only for a run of
        # this repository at the bound head.
        run = json.loads(request(f'{prefix}/actions/runs/{identifier}'))
        if (run.get('id') != int(identifier) or run.get('head_sha') != head['sha']
                or (run.get('repository') or {}).get('full_name') != repo
                or (run.get('head_repository') or {}).get('full_name') != repo
                or (not main_red_run(run, repo, head['sha'], event['branch']) if event else
                    not pr_run(run, repo, pr, head['sha'], head.get('ref')))):
            raise eph.Refused('CI run is not bound to this repository and main-red head/branch' if event else
                              'CI run is not bound to this repository and PR head')
        path = f'{prefix}/actions/runs/{identifier}/jobs'
    elif kind == 'ci-log':
        job = json.loads(request(f'{prefix}/actions/jobs/{identifier}'))
        run_id = job.get('run_id')
        if job.get('id') != int(identifier) or type(run_id) is not int or run_id < 1:
            raise eph.Refused('CI job/run identity is unproved')
        run = json.loads(request(f'{prefix}/actions/runs/{run_id}'))
        if (run.get('id') != run_id or run.get('head_sha') != head['sha']
                or job.get('head_sha') != head['sha']
                or (run.get('repository') or {}).get('full_name') != repo
                or (run.get('head_repository') or {}).get('full_name') != repo
                or (not main_red_run(run, repo, head['sha'], event['branch']) if event else
                    not pr_run(run, repo, pr, head['sha'], head.get('ref')))):
            raise eph.Refused('CI run is not bound to this repository and main-red head/branch' if event else
                              'CI run is not bound to this repository and PR head')
        path = f'{prefix}/actions/jobs/{identifier}/logs'
    elif kind == 'review-comments' and provider.nested_comments:
        return forge_review_comments(prefix, pr, request)
    else:
        # review-comments: the inline review comments on the job's OWN PR
        # PR-triage jobs need it to answer standing inline review findings.
        path = {'pr-comments': f'{prefix}/issues/{pr}/comments',
                'review-comments': f'{prefix}/pulls/{pr}/comments',
                'reviews': f'{prefix}/pulls/{pr}/reviews'}[kind]
    return request(path)


def pr_status(rec, info, request, counted):
    import json
    from .forge_lifecycle import commit_status
    repo, sha = rec['repo'], info['head']['sha']
    if providers.for_record(rec).combined_status:
        status = commit_status(repo, sha, counted)
        checks = [(row['context'], row['status']) for row in status['statuses']]
    else:
        path = f'repos/{repo}/commits/{sha}/check-runs?per_page=100'
        body = json.loads((bounded_get if request is get else request)(path))
        rows = body.get('check_runs') if isinstance(body, dict) else None
        if (not isinstance(rows, list) or len(rows) != body.get('total_count')
                or any(not isinstance(row, dict) or row.get('head_sha') != sha for row in rows)):
            raise eph.Refused('incomplete or unbound PR checks')
        status = dict(sha=sha, check_runs=[
            {k: row.get(k) for k in ('name', 'status', 'conclusion')} for row in rows])
        checks = [(row['name'], row['conclusion']) for row in status['check_runs']]
    held = any(label.get('name') == 'hold' for label in info.get('labels') or [])
    status['held'] = held
    if held and any(name == 'hold-gate' and state == 'failure' for name, state in checks):
        status['hold_gate_note'] = ('The hold label keeps hold-gate red to prevent merging. '
                                    'This alone does not block a review verdict.')
    return json.dumps(status)


def forge_review_comments(prefix, pr, request):
    """Forgejo has no pulls/{n}/comments; its 404 left review jobs blind.

    Inline comments hang off each review, so collect them review by review and
    refuse a page that is malformed or a comment bound to another review.
    """
    import json

    def load(path):
        try:
            return json.loads(request(path))
        except (ValueError, TypeError):
            raise eph.Refused('forge review comments malformed; response UNKNOWN') from None

    reviews = []
    for number in range(1, CI_MAX_PAGES + 1):
        page = load(f'{prefix}/pulls/{pr}/reviews?limit=50&page={number}')
        if not isinstance(page, list) or len(page) > 50:
            raise eph.Refused('forge reviews malformed; response UNKNOWN')
        reviews.extend(page)
        if len(page) < 50:
            break
    else:
        raise eph.Refused('forge review page bound exhausted; response UNKNOWN')
    comments = []
    for review in reviews:
        rid = review.get('id') if isinstance(review, dict) else None
        if type(rid) is not int or rid < 1:
            raise eph.Refused('forge review identity unproved; response UNKNOWN')
        rows = load(f'{prefix}/pulls/{pr}/reviews/{rid}/comments')
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or row.get('pull_request_review_id') != rid
                for row in rows):
            raise eph.Refused('forge review comment is not bound to its review')
        comments.extend(rows)
    return json.dumps(comments)


def forge_ci(rec, kind, identifier, head, request, *, root=None):
    """Forge task IDs are log identities, not GitHub job IDs."""
    import json
    repo, pr = rec['repo'], rec['pr']
    prefix = f'repos/{repo}'
    budget = CI_TOTAL_BYTES

    def load(path):
        nonlocal budget
        raw = request(path)
        size = len(raw.encode('utf-8'))
        budget -= size
        if size > CI_REQUEST_BYTES or budget < 0:
            raise eph.Refused('forge CI byte bound exhausted; response UNKNOWN')
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            raise eph.Refused('forge CI malformed; response UNKNOWN') from None

    def bind(run):
        if (not isinstance(run, dict) or type(run.get('id')) is not int
                or run['id'] < 1 or run.get('commit_sha') != head['sha']
                or not isinstance(run.get('repository'), dict)
                or run['repository'].get('full_name') != repo
                or (run.get('trigger_event') or run.get('event')) not in ('push', 'pull_request', 'pull_request_target')
                or ((run.get('trigger_event') or run.get('event')) != 'push'
                    and run.get('prettyref') != f'#{pr}')
                or run.get('is_fork_pull_request') is not False
                or type(run.get('index_in_repo')) is not int):
            raise eph.Refused('forge CI run is not bound to this repository and PR head')
        return run

    def find_run(field, value):
        # The repository/head lookup admits push CI on the current PR head
        # without relying on PR display references as an identity proof.
        for number in range(1, CI_MAX_PAGES + 1):
            runs = load(f'{prefix}/actions/runs?head_sha={head["sha"]}&limit=50&page={number}')
            rows = runs.get('workflow_runs') if isinstance(runs, dict) else None
            if not isinstance(rows, list) or len(rows) > 50:
                raise eph.Refused('forge CI runs malformed; response UNKNOWN')
            matches = [row for row in rows if isinstance(row, dict)
                       and type(row.get(field)) is int and row[field] == value]
            if matches:
                if len(matches) != 1:
                    raise eph.Refused('forge CI run identity is ambiguous; response UNKNOWN')
                return bind(matches[0])
            if len(rows) < 50:
                raise eph.Refused('forge CI task is not in the bound run')
        raise eph.Refused('forge CI run page bound exhausted; response UNKNOWN')

    run = find_run('id', int(identifier)) if kind == 'ci-run' else None
    selected = []
    previous = None
    total = None
    complete = False
    grew = False
    for number in range(1, FORGE_TASK_MAX_PAGES + 1):
        body = load(f'{prefix}/actions/tasks?limit=50&page={number}')
        tasks = body.get('workflow_runs') if isinstance(body, dict) else None
        observed = body.get('total_count') if isinstance(body, dict) else None
        if (not isinstance(tasks, list) or type(observed) is not int or observed < 0
                or total is not None and observed < total
                or len(tasks) != min(50, max(0, observed - 50 * (number - 1)))):
            raise eph.Refused('forge CI tasks malformed; response UNKNOWN')
        grew |= total is not None and observed > total
        total = observed
        older = False
        page_previous = None
        floor = previous
        for task in tasks:
            if (not isinstance(task, dict) or type(task.get('id')) is not int
                    or task['id'] < 1 or page_previous is not None and task['id'] >= page_previous
                    or type(task.get('run_number')) is not int):
                raise eph.Refused('forge CI task ordering unproved; response UNKNOWN')
            page_previous = task['id']
            # New dispatches shift offsets, repeating IDs from earlier pages.
            if floor is not None and task['id'] >= floor:
                continue
            previous = task['id']
            matches = (task['run_number'] == run['index_in_repo'] if run else task['id'] == int(identifier))
            if matches:
                if task.get('head_sha') != head['sha']:
                    raise eph.Refused('forge CI task head mismatch')
                selected.append(task)
            older |= run is None and task['id'] < int(identifier)
        # Reruns interleave run numbers in task-ID order, so only an exhausted
        # collection proves the complete job list for a run.
        if 50 * (number - 1) + len(tasks) == total:
            complete = not grew
            break
        if run is None and (selected or older):
            break
    else:
        if run is None or not selected:
            raise eph.Refused('forge CI task page bound exhausted; response UNKNOWN')
    if not selected:
        raise eph.Refused('forge CI task is not in the bound run')
    if run is None:
        task = selected[0]
        run = find_run('index_in_repo', task['run_number'])
    fresh = load(f'{prefix}/pulls/{pr}')
    if (not isinstance(fresh, dict) or fresh.get('number') != pr or fresh.get('head') != head
            or (fresh.get('base', {}).get('repo') or {}).get('full_name') != repo):
        raise eph.Refused('PR head moved during forge CI read; response UNKNOWN')
    if kind == 'ci-log':
        return forge_log(repo, identifier, root=root)
    result = {key: run.get(key) for key in ('id', 'index_in_repo', 'commit_sha', 'status', 'workflow_id')}
    result['complete'] = complete
    result['jobs'] = [{key: task.get(key) for key in ('id', 'name', 'status')} for task in selected]
    return json.dumps(result)


def forge_log(repo, identifier, *, root=None):
    """Drain only bounded stdout; reader diagnostics never cross the boundary."""
    import os
    import selectors
    import time
    from .deployment import deployment_default
    reader = deployment_default(root or os.environ.get('SHANTY_ROOT'), 'SHANTY_FORGE_LOG_READER')
    if not reader:
        raise eph.Refused('forge log reader is not declared')
    if not os.path.isabs(reader) or not os.access(reader, os.X_OK) or not os.path.isfile(reader):
        raise eph.Refused('forge log reader is not an absolute executable')
    child = None
    try:
        deadline = time.monotonic() + CI_REQUEST_SECONDS
        child = subprocess.Popen([reader, repo, identifier], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL)
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(reader, CI_REQUEST_SECONDS)
                part = os.read(child.stdout.fileno(), 8192)
                if not part:
                    selector.unregister(child.stdout)
                data.extend(part)
                if len(data) > CI_REQUEST_BYTES:
                    raise eph.Refused('forge CI log byte bound exhausted; response UNKNOWN')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(reader, CI_REQUEST_SECONDS)
        if child.wait(timeout=remaining):
            raise eph.Refused('CI log unavailable or not yet flushed; response UNKNOWN')
        return data.decode('utf-8', errors='replace')
    except (OSError, subprocess.TimeoutExpired):
        raise eph.Refused('CI log unavailable or not yet flushed; response UNKNOWN') from None
    finally:
        if child is not None:
            child.stdout.close()
            if child.poll() is None:
                child.kill()
            child.wait()


def discover(prefix, repo, pr, head, request, *, branch=None, pr_branch=None):
    """Bounded pages per collection; exhausted bounds are UNKNOWN, never absence.

    Run metadata must prove the PR or main-red binding before job metadata is read.
    Only selected metadata is returned: logs and arbitrary URLs are not reads.
    """
    import json

    def page(path, key):
        rows = []
        total = None
        identities = set()
        cap = CI_PAGE_SIZE * CI_MAX_PAGES
        for number in range(1, CI_MAX_PAGES + 1):
            raw = request(f'{path}&per_page={CI_PAGE_SIZE}&page={number}')
            try:
                body = json.loads(raw)
            except (ValueError, TypeError):
                raise eph.Refused('CI discovery malformed; response UNKNOWN') from None
            batch = body.get(key) if isinstance(body, dict) else None
            observed = body.get('total_count') if isinstance(body, dict) else None
            if type(observed) is int and observed > cap:
                raise eph.Refused(f'CI discovery pagination cap {cap} exceeded: '
                                  f'total_count {observed}; response UNKNOWN')
            if (not isinstance(batch, list) or type(observed) is not int or observed < 0
                    or (total is not None and observed != total)
                    or len(batch) != min(CI_PAGE_SIZE, observed - len(rows))):
                raise eph.Refused('CI discovery pagination incomplete; response UNKNOWN')
            total = observed
            for row in batch:
                identity = numeric(row.get('id') if isinstance(row, dict) else None)
                if identity in identities:
                    raise eph.Refused('CI discovery pagination duplicate identity; response UNKNOWN')
                identities.add(identity)
            rows.extend(batch)
            if len(rows) == total:
                return rows
        raise eph.Refused('CI discovery pagination incomplete; response UNKNOWN')

    def numeric(value):
        if type(value) is not int or value < 1:
            raise eph.Refused('CI discovery identity unproved; response UNKNOWN')
        return value

    def label(value):
        if value is not None and (not isinstance(value, str) or len(value) > 256):
            raise eph.Refused('CI discovery metadata malformed; response UNKNOWN')
        return value

    query = f'{prefix}/actions/runs?head_sha={head}'
    if branch is not None:
        query += '&event=push'
    runs = page(query, 'workflow_runs')
    output = []
    for run in runs:
        if branch is not None:
            if not isinstance(run, dict) or not main_red_run(run, repo, head, branch):
                continue
        elif not pr_run(run, repo, pr, head, pr_branch):
            raise eph.Refused('CI discovery run is not bound to this repository and PR head')
        run_id = numeric(run.get('id'))
        jobs = page(f'{prefix}/actions/runs/{run_id}/jobs?filter=latest', 'jobs')
        projected = []
        for job in jobs:
            if (not isinstance(job, dict) or job.get('run_id') != run_id
                    or job.get('head_sha') != head):
                raise eph.Refused('CI discovery job is not bound to this run and PR head')
            projected.append({key: numeric(job.get(key)) if key == 'id' else label(job.get(key))
                              for key in ('id', 'name', 'status', 'conclusion')})
        workflow = run.get('workflow_id')
        output.append({'id': run_id, 'head_sha': head,
                       'path': label(run.get('path')),
                       'workflow_id': workflow if type(workflow) is int and workflow > 0 else None,
                       'status': label(run.get('status')), 'conclusion': label(run.get('conclusion')),
                       'jobs': projected})
    superseded, blocking = classify_runs(output)
    jobs = classify_jobs(output)
    for run in output:
        if run['id'] in superseded:
            run['superseded_by'] = superseded[run['id']]
        for job in run['jobs']:
            if job['id'] in jobs['superseded']:
                job['superseded_by'] = jobs['superseded'][job['id']]
    result = {'head_sha': head, 'complete': True, 'runs': output,
              'superseded_run_ids': sorted(superseded), 'blocking_run_ids': blocking,
              'superseded_job_ids': sorted(jobs['superseded']),
              'blocking_job_ids': jobs['blocking'], 'pending_job_ids': jobs['pending'],
              'hold': hold_state(output), 'ci_state': ci_state(output, blocking, jobs)}
    # Large matrices spend the reader budget on checks that still need attention.
    if sum(len(run['jobs']) for run in output) > CI_SUCCESS_JOB_LIMIT:
        omitted = 0
        for run in output:
            kept = [job for job in run['jobs']
                    if job['status'] != 'completed' or job['conclusion'] != 'success']
            omitted += len(run['jobs']) - len(kept)
            run['jobs'] = kept
        result.update(complete=not omitted, truncated=bool(omitted),
                      omitted_successful_jobs=omitted)
    if branch is not None:
        return json.dumps(result)
    # A concurrent head change invalidates the entire result.
    fresh = json.loads(request(f'{prefix}/pulls/{pr}'))
    if (fresh.get('number') != pr or (fresh.get('head') or {}).get('sha') != head
            or pr_branch is not None and (fresh.get('head') or {}).get('ref') != pr_branch
            or ((fresh.get('head') or {}).get('repo') or {}).get('full_name') != repo
            or ((fresh.get('base') or {}).get('repo') or {}).get('full_name') != repo):
        raise eph.Refused('PR head changed during CI discovery; response UNKNOWN')
    return json.dumps(result)


#: Completed conclusions that never block a verdict on their own.
GREEN_CONCLUSIONS = ('success', 'neutral', 'skipped')


def _hold_gate(run, job):
    # A different workflow can use the same job name even on the same head.
    workflow = run.get('workflow_id')
    return (type(workflow) is int and workflow > 0
            and run.get('path') == '.github/workflows/hold-gate.yml'
            and job.get('name') == 'hold-gate')


def hold_state(runs):
    """Only a fresh successful gate proves release after a label change."""
    gates = [(run['id'], job) for run in runs for job in run.get('jobs') or ()
             if _hold_gate(run, job)]
    if not gates:
        return 'unknown'
    _, gate = max(gates, key=lambda pair: pair[0])
    if gate.get('status') != 'completed':
        return 'unknown'
    return {'failure': 'held', 'success': 'released'}.get(gate.get('conclusion'), 'unknown')


def _hold_only(run):
    jobs = run.get('jobs')
    return bool(jobs) and all(_hold_gate(run, job) for job in jobs)


def classify_runs(runs):
    """({superseded run id: newer run id}, [blocking run ids]) for one head's runs.

    `gh pr checks` lists a cancelled job as a failure, and reviewers repeated it:
    five reviews on 2026-12-17 blocked on runs cancelled by a newer run of the
    same workflow on the same head, while that newer run was still pending. A
    cancelled run with a newer run (higher id) of the same workflow on the same
    head is SUPERSEDED, whatever state the newer run is in; it never blocks. Every
    other completed non-green run except a hold failure blocks, including a cancelled run nothing
    replaced. A run whose workflow is unknown cannot be shown superseded, so it is
    judged on its own conclusion (fail closed)."""
    newest = {}
    for run in runs:
        key = (run.get('head_sha'), run.get('workflow_id'))
        if run.get('workflow_id') is not None and run['id'] > newest.get(key, 0):
            newest[key] = run['id']
    superseded = {}
    blocking = []
    for run in runs:
        newer = newest.get((run.get('head_sha'), run.get('workflow_id')), 0)
        if (run.get('conclusion') == 'cancelled' and run.get('workflow_id') is not None
                and newer > run['id']):
            superseded[run['id']] = newer
        elif run.get('status') == 'completed' and run.get('conclusion') not in GREEN_CONCLUSIONS:
            # A failed gate also turns its parent workflow red. Keep unrelated
            # workflow errors and unreplaced cancellations blocking.
            if (run.get('conclusion') == 'failure'
                    and any(_hold_gate(run, job) and job.get('conclusion') == 'failure'
                            for job in run.get('jobs') or ())
                    and all(_hold_gate(run, job) or job.get('conclusion') in GREEN_CONCLUSIONS
                            for job in run['jobs'])):
                continue
            blocking.append(run['id'])
    return superseded, sorted(blocking)


def classify_jobs(runs):
    """Per-check verdicts: {'superseded': {job: newer run}, 'blocking': [...], 'pending': [...]}.

    Reviewers read `gh pr checks`, which lists every check-run on the head, and
    blocked on the order-independence aggregate of a run that a newer run on the
    same head had cancelled: the aggregate runs under its own `if:` and
    concluded FAILURE while its producers were cancelled (five PRs on
    2026-12-25/26). The run-level rule never reached that check. Every check in
    a superseded run is superseded, whatever its own conclusion, FAILURE
    included. Apart from hold-gate, each other check stands on its own conclusion: completed and not
    green blocks, not completed is pending."""
    superseded_runs, _ = classify_runs(runs)
    superseded, blocking, pending = {}, [], []
    for run in runs:
        for job in run.get('jobs') or ():
            if run['id'] in superseded_runs:
                superseded[job['id']] = superseded_runs[run['id']]
            elif _hold_gate(run, job):
                continue
            elif job.get('status') != 'completed':
                pending.append(job['id'])
            elif job.get('conclusion') not in GREEN_CONCLUSIONS:
                blocking.append(job['id'])
    return {'superseded': superseded, 'blocking': sorted(blocking), 'pending': sorted(pending)}


def ci_state(runs, blocking_runs, jobs):
    """red, pending or green for the head; a superseded run or check never decides it.

    A run with no checks yet, or one still in progress, keeps the head pending:
    a newer run that has not finished never makes a superseded red green."""
    if blocking_runs or jobs['blocking']:
        return 'red'
    superseded_runs, _ = classify_runs(runs)
    runs = [run for run in runs if not _hold_only(run)]
    if not runs or jobs['pending'] or any(
            run['id'] not in superseded_runs and run.get('status') != 'completed' for run in runs):
        return 'pending'
    return 'green'


def metadata_fields(path):
    if '/check-runs?' in path:
        return 'check_runs', ('head_sha', 'name', 'status', 'conclusion')
    if '/actions/runs?' in path:
        return 'workflow_runs', ('id', 'head_sha', 'repository', 'head_repository',
                                 'pull_requests', 'event', 'head_branch', 'status', 'conclusion',
                                 'workflow_id', 'path')
    if re.search(r'/actions/runs/[^/]+/jobs(?:\?|$)', path):
        return 'jobs', ('id', 'run_id', 'head_sha', 'name', 'status', 'conclusion')
    return None, ()


def project_metadata(path, raw):
    """Apply the transport projection to injected readers as well."""
    import json
    key, fields = metadata_fields(path)
    if key is None:
        return raw
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    if not isinstance(body, dict) or not isinstance(body.get(key), list):
        return raw
    rows = []
    for row in body[key]:
        if isinstance(row, dict):
            row = {field: row.get(field) for field in fields}
            for field in ('repository', 'head_repository'):
                if isinstance(row.get(field), dict):
                    row[field] = {'full_name': row[field].get('full_name')}
            if isinstance(row.get('pull_requests'), list):
                row['pull_requests'] = [
                    {'number': pr.get('number')} if isinstance(pr, dict) else pr
                    for pr in row['pull_requests']]
        rows.append(row)
    return json.dumps({'total_count': body.get('total_count'), key: rows})


def bounded_get(path):
    """Bound all attempts by one wall deadline; admit only a successful body."""
    import time
    if re.search(r'/actions/runs/[^/]+/jobs(?:\?|$)', path):
        kind = 'run jobs'
    elif re.search(r'/actions/runs/[^/?]+(?:\?|$)', path):
        kind = 'run'
    elif re.search(r'/actions/runs(?:\?|$)', path):
        kind = 'runs list'
    elif re.search(r'/pulls/[^/?]+(?:\?|$)', path):
        kind = 'pull'
    else:
        kind = 'request'
    deadline = time.monotonic() + CI_REQUEST_SECONDS
    for attempt in range(3):
        if time.monotonic() >= deadline:
            raise eph.Refused(f'CI discovery {kind} transport deadline exhausted; response UNKNOWN')
        code, data, diagnostic = _bounded_attempt(path, deadline, kind)
        if not code:
            try:
                return data.decode('utf-8')
            except UnicodeError:
                raise eph.Refused(f'CI discovery {kind} transport malformed; response UNKNOWN') from None
        status = re.search(r'\(HTTP ([0-9]{3})\)', diagnostic)
        status = int(status[1]) if status else None
        reset = 'connection reset by peer' in diagnostic.lower()
        # Arbitrary gh stderr can carry tokens and credentialed URLs. Project only
        # allowlisted classifications, never the raw diagnostic or request path.
        reason = f'HTTP {status}' if status else 'connection reset' if reset else 'HTTP status UNKNOWN'
        if attempt == 2 or not (status == 429 or status and 500 <= status <= 599
                                or status is None and reset):
            raise eph.Refused(f'CI discovery {kind} transport failed ({reason}); response UNKNOWN')
        delay = CI_RETRY_DELAYS[attempt]
        if time.monotonic() + delay >= deadline:
            raise eph.Refused(f'CI discovery {kind} transport deadline exhausted; response UNKNOWN')
        time.sleep(delay)


def _bounded_attempt(path, deadline, kind):
    """Drain both pipes without letting diagnostics block stdout or grow memory."""
    argv = ['gh', 'api', '--method', 'GET', path]
    key, fields = metadata_fields(path)
    if key:
        # Project before stdout capture so verbose steps cannot exhaust the pipe cap.
        selected = ','.join(fields)
        if key == 'workflow_runs':
            selected = selected.replace('head_repository', 'head_repository: (.head_repository | {full_name})')
            selected = selected.replace(',repository,', ',repository: (.repository | {full_name}),')
            selected = selected.replace('pull_requests', 'pull_requests: [.pull_requests[] | {number}]')
        projection = '{total_count, ' + key + ': [.' + key + '[] | {' + selected + '}]}'
        argv.extend(['--jq', projection])
    return bounded_output(argv, deadline, f'CI discovery {kind}', CI_REQUEST_BYTES)


def bounded_output(argv, deadline, operation, limit, **options):
    import os
    import selectors
    import time
    try:
        child = subprocess.Popen(argv, **options,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        raise eph.Refused(f'{operation} transport unavailable; response UNKNOWN') from None
    data, diagnostic = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            selector.register(child.stderr, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv[0], CI_REQUEST_SECONDS)
                events = selector.select(remaining)
                if not events:
                    raise subprocess.TimeoutExpired(argv[0], CI_REQUEST_SECONDS)
                for key, _ in events:
                    part = os.read(key.fileobj.fileno(), 8192)
                    if not part:
                        selector.unregister(key.fileobj)
                    elif key.fileobj is child.stdout:
                        data.extend(part)
                        if len(data) > limit:
                            raise eph.Refused(f'{operation} transport byte bound exhausted; response UNKNOWN')
                    else:
                        diagnostic.extend(part[:max(0, CI_STDERR_BYTES - len(diagnostic))])
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv[0], CI_REQUEST_SECONDS)
        code = child.wait(timeout=remaining)
        return code, data, ' '.join(diagnostic.decode('utf-8', errors='replace').split())
    except subprocess.TimeoutExpired:
        raise eph.Refused(f'{operation} transport deadline exhausted; response UNKNOWN') from None
    except OSError:
        raise eph.Refused(f'{operation} transport failed (HTTP status UNKNOWN); response UNKNOWN') from None
    finally:
        child.stdout.close()
        child.stderr.close()
        if child.poll() is None:
            child.kill()
        child.wait()
