"""One exact-head Quipu landing followed by a served/watch barrier.

The trusted deployment reader supplies the fresh, complete snapshot. An approval
or a PR body never supplies serving, watch or rank evidence. Missing proof waits.
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
import base64
import math
import time
import urllib.parse
import urllib.request
from pathlib import Path
import re
import stat
import tempfile

REPO = "intigraph/quipu"
SHA = re.compile(r"[0-9a-f]{40}")


def _identity(row):
    return (isinstance(row, dict) and type(row.get("pr")) is int and row["pr"] > 0
            and isinstance(row.get("head"), str) and SHA.fullmatch(row["head"]))


def decision(repo, pr, head, snapshot):
    """Return a waiting reason, or None; UNKNOWN never means an empty queue."""
    if repo.casefold() != REPO:
        return None
    if (not isinstance(snapshot, dict) or snapshot.get("repo") != REPO
            or snapshot.get("branch") != "main" or snapshot.get("complete") is not True
            or not isinstance(snapshot.get("merge_sha"), str)
            or not SHA.fullmatch(snapshot["merge_sha"])):
        return "serial landing snapshot UNKNOWN"
    for name in ("queued", "armed"):
        rows = snapshot.get(name)
        if (not isinstance(rows, list) or len(rows) > 100
                or any(not _identity(row) for row in rows)
                or len({row["pr"] for row in rows}) != len(rows)):
            return f"serial landing {name} coverage UNKNOWN"
    for row in snapshot["queued"] + snapshot["armed"]:
        if (row["pr"], row["head"]) != (pr, head):
            return "another Quipu landing is queued or armed"
    if snapshot.get("deployed_sha") != snapshot["merge_sha"]:
        return "previous Quipu merge has not served"
    if snapshot.get("stable") is not True:
        return "previous Quipu merge has not served stably for 35 minutes"
    if snapshot.get("hold") is not False:
        return "Quipu merge hold active or UNKNOWN"
    return None


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"waiting": {}, "reservation": None, "serving": None}
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > 256 * 1024):
            raise ValueError("serial landing state is unsafe")
        value = json.loads(stream.read(256 * 1024 + 1))
    if (not isinstance(value, dict) or set(value) not in ({"waiting", "reservation"}, {"waiting", "reservation", "serving"})
            or not isinstance(value["waiting"], dict)
            or len(value["waiting"]) > 100
            or any(not _identity(row) or key != str(row["pr"])
                   for key, row in value["waiting"].items())
            or value["reservation"] is not None and (
                not _identity(value["reservation"])
                or not isinstance(value["reservation"].get("base"), str)
                or not SHA.fullmatch(value["reservation"]["base"]))):
        raise ValueError("serial landing state UNKNOWN")
    witness = value.setdefault("serving", None)
    if witness is not None and (not isinstance(witness, dict)
            or not isinstance(witness.get("git_sha"), str) or not SHA.fullmatch(witness["git_sha"])
            or any(type(witness.get(key)) not in (int, float) or not math.isfinite(witness[key])
                   or witness[key] <= 0 for key in ("since", "start"))):
        raise ValueError("serving witness UNKNOWN")
    return value


def _save(path, value):
    fd, name = tempfile.mkstemp(prefix=".serial-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def _locked(root, *, write=True):
    from .ephemeral import ledger_dir
    directory = ledger_dir(root)
    path = directory / "pr-serial-landing.json"
    if write:
        directory.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR if write else os.O_RDONLY
    try:
        fd = os.open(directory / "pr-serial-landing.lock", flags | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        if write:
            raise
        yield path
        return
    with os.fdopen(fd, "a" if write else "r") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("serial landing lock is unsafe")
        fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield path


def admit(root, repo, pr, head, *, read, perform, dry_run=False, machine=None):
    """Hold one cross-process reservation before any remote auto-arm.

    A lost effect reply retains custody. Only a trusted fresh snapshot proving
    the reserved PR closed unmerged, or its merge served and watch clear, frees
    it. Waiting candidates retain exact heads; every retry rechecks approval.
    """
    if repo.casefold() != REPO:
        return perform()
    if not _identity({"pr": pr, "head": head}):
        raise ValueError("invalid serial landing identity")
    if root is None:
        return "approved-waiting", "approved-waiting: serial landing deployment root UNKNOWN"
    with _locked(root, write=not dry_run) as path:
        state = _read(path)
        if state["waiting"].get(str(pr), {}).get("head") == head:
            return "approved-waiting", "approved-waiting: retained head requires manual operator go"
        state["waiting"][str(pr)] = {"pr": pr, "head": head}
        try:
            snapshot = (read(repo) if callable(read) else
                        machine(state.get("serving")) if callable(machine) else None)
            if callable(machine) and isinstance(snapshot, dict):
                state["serving"] = snapshot.get("witness")
        except Exception:
            snapshot = None
        why = decision(repo, pr, head, snapshot)
        reserved = state["reservation"]
        if reserved and (reserved["pr"], reserved["head"]) != (pr, head):
            # Only an exact terminal observation can release an unknown effect.
            terminal = snapshot.get("previous") if isinstance(snapshot, dict) else None
            identity = (isinstance(snapshot, dict) and snapshot.get("repo") == REPO
                        and snapshot.get("branch") == "main" and snapshot.get("complete") is True
                        and isinstance(terminal, dict)
                        and (terminal.get("pr"), terminal.get("head")) == (reserved["pr"], reserved["head"]))
            closed = identity and terminal.get("state") == "closed-unmerged"
            served = (identity and terminal.get("state") == "merged"
                      and terminal.get("merge_sha") == snapshot.get("merge_sha")
                      and terminal.get("merge_sha") != reserved["base"] and why is None)
            if not (closed or served):
                why = "another Quipu landing retains its reservation"
            else:
                state["reservation"] = None
        if why:
            if not dry_run:
                _save(path, state)
            return "approved-waiting", "approved-waiting: " + why
        if dry_run:
            return "dry-run", f"would enable serial auto-merge for {repo}#{pr}@{head}"
        state["reservation"] = {"pr": pr, "head": head, "base": snapshot["merge_sha"]}
        _save(path, state)
        outcome = perform()
        state["waiting"].pop(str(pr), None)
        _save(path, state)
        return outcome


def pending(root):
    """Retained approved heads for the existing PR-event drain to re-evaluate."""
    with _locked(root, write=False) as path:
        return list(_read(path)["waiting"].values())


_QUEUE = '''query { repository(owner:"intigraph",name:"quipu") {
 nameWithOwner mergeQueue(branch:"main") { entries(first:100) {
 totalCount pageInfo { hasNextPage } nodes { pullRequest { number headRefOid } }
 } } } }'''


def _http_json(url, *, authorization=None):
    headers = {"Accept": "application/json, text/plain", "Cache-Control": "no-cache"}
    if authorization:
        headers["Authorization"] = authorization
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        if urllib.parse.urlsplit(url).path == '/metrics':
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise ValueError('current process metrics coverage UNKNOWN')
            rows = re.findall(rb'^process_start_time_seconds ([0-9.eE+-]+)$', body, re.MULTILINE)
            if len(rows) != 1:
                raise ValueError('current process identity UNKNOWN')
            return {'process_start_time_seconds': float(rows[0])}
        return json.load(response)


def machine_read(*, gh, run, get=_http_json, now=time.time, home=None, witness=None):
    """Read existing machine sources; no writer, poller or automatic enqueue.

    Exceptions become UNKNOWN at admit(). Credentials remain inside this reader.
    The immutable serving binary and its stable process start bind the SHA watch.
    """
    home = Path.home() if home is None else Path(home)
    serving_url = os.environ.get('QUIPU_SERVER', '').rstrip('/')
    metrics_url = os.environ.get('SHANTY_SERIAL_METRICS_URL', '').rstrip('/')
    password_file = os.environ.get('ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE', '')
    hold_file = os.environ.get('SHANTY_SERIAL_HOLD_FILE', '')
    if not all((serving_url, metrics_url, password_file, hold_file)):
        raise ValueError('serial machine reader coordinates UNKNOWN')
    if any(urllib.parse.urlsplit(url).scheme not in ('http', 'https')
           or not urllib.parse.urlsplit(url).hostname for url in (serving_url, metrics_url)):
        raise ValueError('invalid machine reader coordinates')
    hold_path = Path(hold_file).expanduser()
    # lstat preserves dangling holds and propagates permission errors as UNKNOWN.
    try:
        hold_path.lstat()
        held = True
    except FileNotFoundError:
        held = False
    merged_pr = {}
    def main():
        row = gh(f'repos/{REPO}/commits/main')
        sha = row.get('sha')
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise ValueError('main SHA UNKNOWN')
        prs = gh(f'repos/{REPO}/commits/{sha}/pulls?per_page=100')
        if (not isinstance(prs, list) or len(prs) >= 100
                or not any(p.get('merged_at') and p.get('merge_commit_sha') == sha
                           and (p.get('base') or {}).get('ref') == 'main'
                           and ((p.get('base') or {}).get('repo') or {}).get('full_name') == REPO
                           for p in prs)):
            raise ValueError('last main merge UNKNOWN')
        matching = [p for p in prs if p.get('merged_at') and p.get('merge_commit_sha') == sha
                    and (p.get('base') or {}).get('ref') == 'main'
                    and ((p.get('base') or {}).get('repo') or {}).get('full_name') == REPO]
        if len(matching) != 1:
            raise ValueError('last merge PR ambiguous')
        merged_pr.update(matching[0])
        return sha
    merge = main()
    observed_at = now()
    before = get(serving_url + '/version')
    def current_process():
        value = get(serving_url + '/metrics').get('process_start_time_seconds')
        return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None
    live_start = current_process()
    credential = Path(password_file).expanduser().read_text().strip()
    if not credential:
        raise ValueError('metrics credential UNKNOWN')
    authorization = 'Basic ' + base64.b64encode(('aegis:' + credential).encode()).decode()
    def sample(query, at):
        payload = get(metrics_url + '/api/v1/query?' + urllib.parse.urlencode(
            {'query': query, 'time': at}), authorization=authorization)
        data = payload.get('data') or {}
        rows = data.get('result')
        if (payload.get('status') != 'success' or payload.get('warnings')
                or data.get('resultType') != 'vector' or not isinstance(rows, list) or len(rows) != 1
                or (rows[0].get('metric') or {}).get('job') != 'quipu'):
            raise ValueError('serving process UNKNOWN')
        stamp, value = rows[0]['value']
        if not math.isfinite(float(stamp)) or not -1 <= at-float(stamp) <= 90:
            raise ValueError('metrics query stale')
        return float(value)
    def process():
        at = now()
        query = 'process_start_time_seconds{job="quipu"}'
        start = sample(query, at)
        # Instant-vector timestamps are evaluation time, not scrape time.
        scraped = sample('timestamp(' + query + ')', at)
        if not all(math.isfinite(v) for v in (at, start, scraped)) or not -1 <= at-scraped <= 90:
            raise ValueError('serving process sample stale')
        return at, start, scraped
    at, start, scraped = process()
    # A stable process cannot change its compiled git SHA. Re-read serving and
    # main identities around the metrics and native queue reads to detect drift.
    answer = run(['gh', 'api', 'graphql', '-f', 'query=' + _QUEUE],
                 capture_output=True, text=True, timeout=60)
    if answer.returncode:
        raise ValueError('queue UNKNOWN')
    result = json.loads(answer.stdout)
    repository = (result.get('data') or {}).get('repository') or {}
    entries = ((repository.get('mergeQueue') or {}).get('entries') or {})
    nodes = entries.get('nodes')
    if (result.get('errors') or repository.get('nameWithOwner') != REPO
            or not isinstance(nodes, list) or len(nodes) >= 100
            or entries.get('totalCount') != len(nodes)
            or (entries.get('pageInfo') or {}).get('hasNextPage') is not False):
        raise ValueError('complete queue UNKNOWN')
    queued = [dict(pr=n['pullRequest']['number'], head=n['pullRequest']['headRefOid']) for n in nodes]
    after_at, after_start, after_scraped = process()
    if after_start != start or after_at-at > 90:
        raise ValueError('serving process changed or observation expired')
    live_after_start = current_process()
    after = get(serving_url + '/version')
    if before.get('git_sha') != after.get('git_sha') or main() != merge:
        raise ValueError('serving or main SHA moved')
    served = after.get('git_sha')
    if not isinstance(served, str) or not SHA.fullmatch(served):
        raise ValueError('served SHA UNKNOWN')
    # A recent scrape can still belong to the previous process. The first
    # observed SHA/start pair starts a durable 35-minute witness; neither age
    # nor two immediate version reads can substitute for that observation.
    bound = (isinstance(witness, dict) and witness.get('git_sha') == served
             and witness.get('start') == start
             and type(witness.get('since')) in (int, float)
             and math.isfinite(witness['since']) and 0 < witness['since'] <= observed_at)
    if not bound:
        witness = dict(git_sha=served, since=observed_at, start=start)
    stable = (bound and live_start is not None and live_start == start == live_after_start
              and at-witness['since'] >= 35*60
              and scraped > witness['since'] and after_scraped > witness['since']
              and 0 < start <= at-35*60)
    return dict(repo=REPO, branch='main', complete=True, merge_sha=merge,
                deployed_sha=after.get('git_sha'), queued=queued, armed=[], order=[],
                stable=stable, witness=witness, hold=held,
                previous=dict(pr=merged_pr.get('number'), head=(merged_pr.get('head') or {}).get('sha'),
                              state='merged', merge_sha=merge))
