"""Controller-built reads for an attended task's own PR; never accept API paths."""
import re
import subprocess

from . import ephemeral as eph

KINDS = ('pr', 'pr-comments', 'review-comments', 'reviews', 'commit', 'ci-run', 'ci-log')


def get(path):
    result = subprocess.run(['gh', 'api', '--method', 'GET', path],
                            capture_output=True, text=True, timeout=60)
    if result.returncode:
        # Do not relay transport diagnostics, which can include credentials.
        raise eph.Refused('job read failed; response UNKNOWN')
    return result.stdout


def read(rec, kind, identifier=None, *, request=get):
    """Bind every request to fresh forge evidence, including the CI job's run."""
    import json
    if (not rec or not eph.source_job(rec) or rec.get('uid_binding')
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', str(rec.get('repo', '')))
            or type(rec.get('pr')) is not int or rec['pr'] < 1):
        raise eph.Refused('read requires a live attended source job bound to its own PR')
    if kind not in KINDS:
        raise eph.Refused('unknown job read kind')
    if kind in ('ci-log', 'ci-run'):
        if not re.fullmatch(r'[1-9][0-9]*', identifier or ''):
            raise eph.Refused(f'{kind} requires a numeric id')
    elif kind == 'commit':
        if not eph._SHA.fullmatch(identifier or ''):
            raise eph.Refused('commit requires a full PR head SHA')
    elif identifier is not None:
        raise eph.Refused('this read takes no identifier')
    repo, pr = rec['repo'], rec['pr']
    prefix = f'repos/{repo}'
    body = request(f'{prefix}/pulls/{pr}')
    info = json.loads(body)
    head = info.get('head') or {}
    if (info.get('number') != pr or (info.get('base', {}).get('repo') or {}).get('full_name') != repo
            or (head.get('repo') or {}).get('full_name') != repo
            or not eph._SHA.fullmatch(head.get('sha') or '')):
        raise eph.Refused('PR repository/head binding is unproved; forks are not admitted')
    if kind == 'pr':
        return body
    if kind == 'commit':
        if identifier != head['sha']:
            raise eph.Refused('commit is not the current job PR head')
        path = f'{prefix}/commits/{identifier}'
    elif kind == 'ci-run':
        # The run's job list (to find a job id for ci-log), only for a run of
        # this repository at the current PR head.
        run = json.loads(request(f'{prefix}/actions/runs/{identifier}'))
        if (run.get('id') != int(identifier) or run.get('head_sha') != head['sha']
                or (run.get('repository') or {}).get('full_name') != repo
                or (run.get('head_repository') or {}).get('full_name') != repo
                or not any(p.get('number') == pr for p in run.get('pull_requests', []))):
            raise eph.Refused('CI run is not bound to this repository and PR head')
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
                or not any(p.get('number') == pr for p in run.get('pull_requests', []))):
            raise eph.Refused('CI run is not bound to this repository and PR head')
        path = f'{prefix}/actions/jobs/{identifier}/logs'
    else:
        # review-comments: the inline review comments on the job's OWN PR
        # PR-triage jobs need it to answer standing inline review findings.
        path = {'pr-comments': f'{prefix}/issues/{pr}/comments',
                'review-comments': f'{prefix}/pulls/{pr}/comments',
                'reviews': f'{prefix}/pulls/{pr}/reviews'}[kind]
    return request(path)
