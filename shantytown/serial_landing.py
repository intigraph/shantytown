"""One exact-head Quipu landing followed by a served/watch barrier.

The trusted deployment reader supplies the fresh, complete snapshot. An approval
or a PR body never supplies serving, watch or rank evidence. Missing proof waits.
"""
from __future__ import annotations

from datetime import datetime, timezone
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


def automatic():
    return os.environ.get("SHANTY_SERIAL_AUTO_ENQUEUE") == "1"


def admit(root, repo, pr, head, *, read, perform, dry_run=False, machine=None, selected=None):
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
        retained = state["waiting"].get(str(pr), {}).get("head") == head
        reserved = state["reservation"]
        if reserved and (reserved["pr"], reserved["head"]) == (pr, head):
            return "approved-waiting", "approved-waiting: already reserved, no retry"
        if selected is not None:
            if not automatic() or not retained:
                return "approved-waiting", "approved-waiting: selection expired"
        elif automatic():
            if not dry_run and not retained:
                if len(state["waiting"]) >= 100 and str(pr) not in state["waiting"]:
                    raise ValueError("serial waiting capacity reached")
                state["waiting"][str(pr)] = dict(pr=pr, head=head)
                _save(path, state)
            return "approved-waiting", "approved-waiting: pending ranked serial pass"
        elif retained:
            return "approved-waiting", "approved-waiting: retained head requires manual operator go"
        state["waiting"][str(pr)] = {"pr": pr, "head": head}
        try:
            snapshot = (read(repo) if callable(read) else
                        machine(state.get("serving")) if callable(machine) else None)
            if callable(machine) and isinstance(snapshot, dict):
                state["serving"] = snapshot.get("witness")
        except EvidenceUnknown as exc:
            if not dry_run:
                _save(path, state)
            return "approved-waiting", f"approved-waiting: machine UNKNOWN ({exc})"
        except Exception:
            snapshot = None
        why = (decision(repo, None, None, snapshot) if selected is not None
               else decision(repo, pr, head, snapshot))
        if reserved:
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
        if selected is not None and not why:
            why = selected(snapshot["merge_sha"])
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


class EvidenceUnknown(ValueError):
    """A bounded diagnostic from local checks. Never include external values."""


def _diagnostic(exc):
    # Arbitrary reader exceptions can include URLs, credentials or response bodies.
    return str(exc) if isinstance(exc, EvidenceUnknown) else type(exc).__name__


def _http_json(url, *, authorization=None):
    headers = {"Accept": "application/json, text/plain", "Cache-Control": "no-cache"}
    if authorization:
        headers["Authorization"] = authorization
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        if urllib.parse.urlsplit(url).path == '/metrics':
            return _process_start(response)
        return json.load(response)


#: Live Quipu /metrics outgrew a flat 1 MiB read (1.46 MB, mostly per-client
#: request counters), which refused every serial landing at the machine stage.
#: The bound stays hard: past it, the process identity is UNKNOWN.
METRICS_LIMIT = 8 * 1024 * 1024
_PROCESS_START = re.compile(rb'process_start_time_seconds ([0-9.eE+-]+)')


def _process_start(response):
    """Stream the exposition line by line and stop at the unlabelled series."""
    seen = 0
    while True:
        line = response.readline(METRICS_LIMIT - seen + 1)
        seen += len(line)
        if seen > METRICS_LIMIT:
            raise EvidenceUnknown('current process metrics coverage UNKNOWN')
        if not line:
            raise EvidenceUnknown('current process identity UNKNOWN')
        match = _PROCESS_START.fullmatch(line.rstrip(b'\r\n'))
        if match:
            break
    try:
        value = float(match[1])
    except ValueError:
        raise EvidenceUnknown('current process identity UNKNOWN') from None
    # A duplicate sample later in the same family is ambiguous identity.
    while seen <= METRICS_LIMIT:
        line = response.readline(METRICS_LIMIT - seen + 1)
        seen += len(line)
        if not line.startswith(b'process_start_time_seconds'):
            break
        if _PROCESS_START.fullmatch(line.rstrip(b'\r\n')):
            raise EvidenceUnknown('current process identity UNKNOWN')
    return {'process_start_time_seconds': value}


def machine_read(*, gh, run, get=_http_json, now=time.time, home=None, witness=None):
    """Read existing machine sources; no writer, poller or automatic enqueue.

    Exceptions become UNKNOWN at admit(). Credentials remain inside this reader.
    The immutable serving binary and its stable process start bind the SHA watch.
    """
    home = Path.home() if home is None else Path(home)
    serving_url = os.environ.get('QUIPU_SERVER', '').rstrip('/')
    metrics_url = os.environ.get('SHANTY_SERIAL_METRICS_URL', '').rstrip('/')
    password_file = os.environ.get('ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE', '')
    # The Basic user name pairs with that password file, as the governor's own
    # push does; it has no built-in default, so an unset one holds admission.
    metrics_user = os.environ.get('ST_GOVERNOR_PUSHGATEWAY_USER', '').strip()
    hold_file = os.environ.get('SHANTY_SERIAL_HOLD_FILE', '')
    missing = [key for key, value in (
        ('QUIPU_SERVER', serving_url), ('SHANTY_SERIAL_METRICS_URL', metrics_url),
        ('ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE', password_file),
        ('ST_GOVERNOR_PUSHGATEWAY_USER', metrics_user),
        ('SHANTY_SERIAL_HOLD_FILE', hold_file),
    ) if not value]
    # A colon cannot be told from the separator in Basic credentials, and a
    # control character would forge a header line; refuse rather than send.
    if metrics_user and (':' in metrics_user or any(not c.isprintable() for c in metrics_user)):
        raise EvidenceUnknown('ST_GOVERNOR_PUSHGATEWAY_USER is malformed (no colon or control characters)')
    if missing:
        raise EvidenceUnknown('missing reader coordinates: ' + ', '.join(missing))
    if any(urllib.parse.urlsplit(url).scheme not in ('http', 'https')
           or not urllib.parse.urlsplit(url).hostname for url in (serving_url, metrics_url)):
        raise EvidenceUnknown('invalid machine reader coordinates')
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
            raise EvidenceUnknown('main SHA UNKNOWN')
        prs = gh(f'repos/{REPO}/commits/{sha}/pulls?per_page=100')
        if not isinstance(prs, list) or len(prs) >= 100:
            raise EvidenceUnknown('incomplete main PR coverage')
        matching = [p for p in prs if p.get('merged_at') and p.get('merge_commit_sha') == sha
                    and (p.get('base') or {}).get('ref') == 'main'
                    and ((p.get('base') or {}).get('repo') or {}).get('full_name') == REPO]
        if not matching:
            raise EvidenceUnknown('no matching merged PR for main')
        if len(matching) != 1:
            raise EvidenceUnknown('last merge PR ambiguous')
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
        raise EvidenceUnknown('metrics credential UNKNOWN')
    authorization = 'Basic ' + base64.b64encode((metrics_user + ':' + credential).encode()).decode()
    def sample(query, at):
        payload = get(metrics_url + '/api/v1/query?' + urllib.parse.urlencode(
            {'query': query, 'time': at}), authorization=authorization)
        data = payload.get('data') or {}
        rows = data.get('result')
        if (payload.get('status') != 'success' or payload.get('warnings')
                or data.get('resultType') != 'vector' or not isinstance(rows, list) or len(rows) != 1
                or (rows[0].get('metric') or {}).get('job') != 'quipu'):
            raise EvidenceUnknown('serving process UNKNOWN')
        stamp, value = rows[0]['value']
        if not math.isfinite(float(stamp)) or not -1 <= at-float(stamp) <= 90:
            raise EvidenceUnknown('metrics query stale')
        return float(value)
    def process():
        at = now()
        query = 'process_start_time_seconds{job="quipu"}'
        start = sample(query, at)
        # Instant-vector timestamps are evaluation time, not scrape time.
        scraped = sample('timestamp(' + query + ')', at)
        if not all(math.isfinite(v) for v in (at, start, scraped)) or not -1 <= at-scraped <= 90:
            raise EvidenceUnknown('serving process sample stale')
        return at, start, scraped
    at, start, scraped = process()
    # A stable process cannot change its compiled git SHA. Re-read serving and
    # main identities around the metrics and native queue reads to detect drift.
    query = _QUEUE
    if automatic():
        # Auto-merge requests can precede native queue membership.
        query = query.replace("nameWithOwner", """nameWithOwner
          pullRequests(first:100, states:OPEN, baseRefName:"main") {
            totalCount pageInfo { hasNextPage }
            nodes { number headRefOid autoMergeRequest { enabledAt } }
          }""")
    answer = run(['gh', 'api', 'graphql', '-f', 'query=' + query],
                 capture_output=True, text=True, timeout=60)
    if answer.returncode:
        raise EvidenceUnknown('queue UNKNOWN')
    result = json.loads(answer.stdout)
    repository = (result.get('data') or {}).get('repository') or {}
    entries = ((repository.get('mergeQueue') or {}).get('entries') or {})
    nodes = entries.get('nodes')
    if (result.get('errors') or repository.get('nameWithOwner') != REPO
            or not isinstance(nodes, list) or len(nodes) >= 100
            or entries.get('totalCount') != len(nodes)
            or (entries.get('pageInfo') or {}).get('hasNextPage') is not False):
        raise EvidenceUnknown('complete queue UNKNOWN')
    queued = [dict(pr=n['pullRequest']['number'], head=n['pullRequest']['headRefOid']) for n in nodes]
    armed = []
    if automatic():
        pulls = repository.get("pullRequests") or {}
        rows = pulls.get("nodes")
        if (not isinstance(rows, list) or pulls.get("totalCount") != len(rows)
                or (pulls.get("pageInfo") or {}).get("hasNextPage") is not False
                or len({row["number"] for row in rows}) != len(rows)):
            raise EvidenceUnknown("complete arm coverage UNKNOWN")
        armed = [dict(pr=row["number"], head=row["headRefOid"]) for row in rows
                 if row["autoMergeRequest"] is not None]
    after_at, after_start, after_scraped = process()
    if after_start != start or after_at-at > 90:
        raise EvidenceUnknown('serving process changed or observation expired')
    live_after_start = current_process()
    after = get(serving_url + '/version')
    if before.get('git_sha') != after.get('git_sha') or main() != merge:
        raise EvidenceUnknown('serving or main SHA moved')
    served = after.get('git_sha')
    if not isinstance(served, str) or not SHA.fullmatch(served):
        raise EvidenceUnknown('served SHA UNKNOWN')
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
                deployed_sha=after.get('git_sha'), queued=queued, armed=armed, order=[],
                stable=stable, witness=witness, hold=held,
                previous=dict(pr=merged_pr.get('number'), head=(merged_pr.get('head') or {}).get('sha'),
                              state='merged', merge_sha=merge))


def candidate(row, base, *, gh, run, verdict, priority, review_mode="non-author"):
    """Return a sort key or a known exclusion. Unreadable evidence aborts ranking.

    `review_mode` is the repo's Quipu policy (ephemeral.review_mode_from_rows).
    "none" waives only the APPROVE, through the same auto_merge_gate the arm
    uses; holds, outside authors, change requests, .github and CI still gate."""
    from . import ephemeral as eph
    from .release_author import release_branch

    pr, head = row["pr"], row["head"]
    path = f"repos/{REPO}/pulls/{pr}"
    info = gh(path)
    if info["number"] != pr or not SHA.fullmatch(info["head"]["sha"]):
        raise EvidenceUnknown("PR identity UNKNOWN")
    if info["head"]["sha"] != head:
        return "head changed after approval"
    if info["state"] == "closed":
        return "closed"
    if info["state"] != "open" or type(info["draft"]) is not bool:
        raise EvidenceUnknown("PR state UNKNOWN")
    if info["draft"]:
        return "draft"
    if info["base"]["ref"] != "main" or info["base"]["sha"] != base:
        raise EvidenceUnknown("base changed")
    if not info["head"]["ref"] or not isinstance(info["labels"], list):
        raise EvidenceUnknown("branch or labels UNKNOWN")
    if release_branch(info):
        return "release PR"
    if {label["name"].casefold() for label in info["labels"]} & {"hold", "do-not-merge"}:
        return "operator hold"
    if info["auto_merge"] is not None:
        return "already armed"
    if info["mergeable_state"] in (None, "unknown"):
        raise EvidenceUnknown("merge state UNKNOWN")
    if info["mergeable_state"] != "clean":
        return "merge state not CLEAN"
    files = gh(path + "/files?per_page=100")
    if not isinstance(files, list) or not 0 < len(files) == info["changed_files"] < 100:
        raise EvidenceUnknown("file coverage UNKNOWN")
    for file in files:
        names = [file["filename"]]
        if file["status"] == "renamed" or "previous_filename" in file:
            names.append(file["previous_filename"])
        if any(name.casefold().startswith(".github/") for name in names):
            return ".github requires attended landing"
    events = gh(f"repos/{REPO}/issues/{pr}/events?per_page=100")
    if not isinstance(events, list) or len(events) >= 100:
        raise EvidenceUnknown("queue history UNKNOWN")
    if any(e["event"] == "removed_from_merge_queue" and e.get("commit_id") in (None, head)
           for e in events):
        return "dequeued head requires manual go"
    reviews = gh(path + "/reviews?per_page=100")
    if not isinstance(reviews, list) or len(reviews) >= 100:
        raise EvidenceUnknown("reviews UNKNOWN")
    signed = verdict(pr, info["node_id"], head)
    comments = eph.pr_comments(gh, REPO, pr)
    for comment in comments:
        first = comment["body"].split("\n", 1)[0].strip()
        if eph._VERDICT_COMMENT.fullmatch(first) and (
                not comment.get("author_association") or not comment.get("created_at")):
            raise EvidenceUnknown("verdict comment UNKNOWN")
    rows = eph.review_verdicts(reviews, comments, signed)
    for entry in rows:
        stamp = datetime.fromisoformat(entry["at"])
        if stamp.tzinfo is None:
            raise EvidenceUnknown("approval time UNKNOWN")
        entry["at"] = stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if signed.get("blocking") or eph.outstanding_change_request(head, rows):
        return "outstanding REQUEST CHANGES"
    agents = [v for v in rows if not v["source"].startswith("review by ")]
    if review_mode == "none":
        # Under "none" the serial pass demanded an APPROVE nobody posts, so no
        # Quipu PR ever ranked. Age falls back to the latest verdict, if any.
        if why := eph.auto_merge_gate(head, info, reviews, signed, "none",
                                      repo=REPO, comments=comments):
            return why
        latest = max((v["at"] for v in agents), default="")
    else:
        if not agents:
            return "no ephemeral approval"
        latest = max(v["at"] for v in agents)
        if any(v["at"] == latest and (v["head"] != head or v["verdict"] != "approve")
               for v in agents):
            return "latest ephemeral verdict is not APPROVE at current head"
    checks = run(["gh", "pr", "checks", str(pr), "--repo", REPO, "--required", "--json", "bucket"],
                 capture_output=True, text=True, timeout=60)
    buckets = json.loads(checks.stdout)
    if not isinstance(buckets, list) or not buckets:
        raise EvidenceUnknown("required checks UNKNOWN")
    if any(check["bucket"] != "pass" for check in buckets):
        return "required checks not green"
    if checks.returncode:
        raise EvidenceUnknown("required checks UNKNOWN")
    rank = priority(pr)
    if type(rank) is not int or rank < 0:
        raise EvidenceUnknown("item priority UNKNOWN")
    return rank, latest, pr


def drain(root, *, machine, inspect, arm, log=print):
    """Rank retained approvals once. Admission rechecks under the serial lock."""
    if not automatic():
        return
    from .pr_drain_budget import Exhausted

    rows = []
    reported = set()
    stage = "state"

    def report(row, reason):
        reported.add(row["pr"])
        log(f"serial-landing {REPO}#{row['pr']}@{row['head']} {reason}")

    try:
        with _locked(root) as path:
            state = _read(path)
            rows = list(state["waiting"].values())
            if not rows:
                return
            stage = "machine"
            proof = machine(state["serving"])
            why = decision(REPO, None, None, proof)
            if isinstance(proof, dict) and proof.get("witness"):
                state["serving"] = proof["witness"]
                stage = "save witness"
                _save(path, state)
            if why:
                for row in rows:
                    report(row, "skipped: " + why)
                return
        ranked = []
        obsolete = []
        for row in rows:
            stage = f"inspect PR #{row['pr']}"
            key = inspect(row, proof["merge_sha"])
            if isinstance(key, str):
                report(row, "skipped: " + key)
                if key in {"closed", "head changed after approval"}:
                    obsolete.append(row)
            else:
                ranked.append((key, row))
        stage = "ranking"
        if obsolete:
            with _locked(root) as path:
                state = _read(path)
                for row in obsolete:
                    number = str(row["pr"])
                    if state["waiting"].get(number) == row:
                        del state["waiting"][number]
                _save(path, state)
        if not ranked:
            return
        ranked.sort()
        key, winner = ranked[0]
        for _, row in ranked[1:]:
            report(row, "skipped: lower in serial order")

        def selected(base):
            fresh = inspect(winner, base)
            if isinstance(fresh, str):
                return fresh
            if fresh != key or base != proof["merge_sha"]:
                return "selection changed"

        rows = [winner]
        stage = "admission"
        outcome, line = arm(winner, selected)
        report(winner, outcome if outcome in {"merged", "enqueued", "auto-merge"}
               else "skipped: " + line)
    except Exception as exc:
        if not rows:
            log(f"serial-landing state UNKNOWN ({type(exc).__name__})")
        for row in rows:
            if row["pr"] not in reported:
                report(row, f"skipped: UNKNOWN ({stage}: {_diagnostic(exc)})")
        if isinstance(exc, Exhausted):
            raise
