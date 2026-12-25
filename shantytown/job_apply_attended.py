"""Apply jobs under the ordinary job account, when the deployment allows them.

The protected path (job_apply) needs a separate Unix account per slot. Where no
such account exists, every install waited for one person to run the dispatcher
by hand. This path starts that same reviewed dispatcher and nothing else. It is
NOT an isolation boundary: the job has the reach of the account it runs under,
so the dispatcher's own holds, locks and gates stay the authority.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
import hashlib
import os
from pathlib import Path
import re
import subprocess
import time

from . import ephemeral as eph
from .job_apply import _TOKEN, sequence

_LISTS = ("refuse_groups", "refuse_tags", "ignore_checks")
_KEYS = {"attended", "dispatcher", "preflight_repo", "lock_dir", "agent", "guard", "verify", *_LISTS}
_PATTERN = re.compile(r"[A-Za-z0-9_.*-]{1,128}")
# Enough for the dispatcher's own forge and host reads. Everything else is
# dropped: an inherited override could waive the dispatcher's rehearsal gate.
_ENV = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR")
_BOUND = 300


def configuration(table) -> dict:
    """Validate [ephemeral.apply]. ValueError names the bad key."""
    if not isinstance(table, dict):
        raise ValueError("apply must be a table")
    if unknown := sorted(set(table) - _KEYS):
        raise ValueError("apply has unknown key(s): " + ", ".join(unknown))
    out = dict(table)
    if type(out.setdefault("attended", False)) is not bool:
        raise ValueError("apply.attended must be true or false")
    for key in _LISTS:
        rows = out.setdefault(key, [])
        # A misspelt entry would silently protect nothing.
        if not isinstance(rows, list) or any(
                not isinstance(r, str) or not r.strip()
                or key != "ignore_checks" and not _PATTERN.fullmatch(r) for r in rows):
            raise ValueError(f"apply.{key} must be a list of names")
    for key in ("dispatcher", "preflight_repo", "lock_dir"):
        if key in out and not _absolute(out[key]):
            raise ValueError(f"apply.{key} must be an absolute path")
    if "dispatcher" in out and Path(out["dispatcher"]).parts[-2:] != ("scripts", "ansible-apply-dispatch.sh"):
        raise ValueError("apply.dispatcher must be the manual apply dispatcher")
    if "agent" in out and not (isinstance(out["agent"], str) and _TOKEN.fullmatch(out["agent"])):
        raise ValueError("apply.agent must be a dispatcher identity name")
    for key in ("guard", "verify"):
        if key in out and not (isinstance(out[key], list) and out[key] and len(out[key]) <= 64
                               and all(isinstance(a, str) and a and "\0" not in a for a in out[key])
                               and _absolute(out[key][0])):
            raise ValueError(f"apply.{key} must be a command with an absolute executable")
    if out["attended"] and (missing := [k for k in ("dispatcher", "preflight_repo", "verify") if k not in out]):
        raise ValueError("apply.attended needs " + ", ".join(missing))
    return out


def _absolute(value):
    return (isinstance(value, str) and not any(c in value for c in "\r\n\0")
            and Path(value).is_absolute() and ".." not in Path(value).parts)


def enabled(policy) -> bool:
    return bool((getattr(policy, "apply", {}) or {}).get("attended"))


def scope_refusal(limit, tags, table) -> str:
    """Why the deployment keeps this scope away from apply jobs, or "".

    Names only: a host outside a listed group's NAME is not recognised as its
    member, so the list also names the hosts it protects."""
    for key, kind, names in (("refuse_groups", "group", [limit]), ("refuse_tags", "tag", tags.split(","))):
        for name in names:
            for pattern in table.get(key, []):
                if fnmatchcase(name.lower(), pattern.lower()):
                    return (f"{kind} {name} is not for apply jobs ([ephemeral.apply] {key}: {pattern}); "
                            "nothing was launched")
    return ""


def require_green(req, api, ignore=()):
    """Every check a push or schedule left on the exact commit has succeeded.

    Manual workflow runs are left out. Each rehearsal and apply reports on this
    same commit, so counting them made one group's running apply refuse every
    other group. The dispatcher checks push CI again before it applies."""
    from .forge_lifecycle import commit_status
    try:
        status = commit_status(req.repo, req.head, api)
    except Exception as error:
        raise eph.Refused(f"checks on --ref UNKNOWN ({type(error).__name__})") from None
    rows = [r for r in status["statuses"]
            if r["context"] not in ignore and not r["context"].endswith("(workflow_dispatch)")]
    if not rows:
        raise eph.Refused("no checks are recorded on --ref; green is unproved")
    if bad := sorted(f"{r['context']}={r['status']}" for r in rows if r["status"] != "success"):
        raise eph.Refused("checks on --ref are not complete and green: " + ", ".join(bad)[:400])


def holders(root, repo, limit) -> list[str]:
    """Live apply jobs on this target group. The caller holds the ledger lock."""
    return [r["name"] for r in eph.live(root) if r.get("job") == "apply"
            and _group(r.get("repo") or "", r.get("limit") or "") == _group(repo, limit)]


def _group(repo, limit):
    # The forge and the inventory both ignore case; an exact comparison let
    # another spelling of --repo take the same group a second time.
    return repo.lower(), limit.lower()


# --- the hold on a group whose apply nobody saw finish --------------------------
#
# One apply per group used to end with the JOB. A deadline, --stop or a usage
# limit freed the group while the forge run could still be changing it. The hold
# is a file of its own, on disk before the dispatcher starts: a killed process
# writes nothing afterwards, and job records are archived and removed.

def _holds(root) -> Path:
    return eph.ledger_dir(root) / "apply-holds"


def _hold_path(root, repo, limit) -> Path:
    key = "\0".join(_group(repo, limit)).encode()
    return _holds(root) / (hashlib.sha256(key).hexdigest() + ".json")


def _read_hold(root, path) -> dict | None:
    try:
        hold = eph._read_record(root, path, trusted=True)
        if all(isinstance(hold[key], str) and hold[key] for key in ("job", "repo", "limit")):
            return hold
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, eph.Refused):
        pass
    raise eph.Refused(f"the hold of an earlier apply is unreadable, outcome UNKNOWN: {path}")


def _clear_command(job):
    return f"st agent spawn --clear-apply {job} --reason TEXT"


def require_free(root, repo, limit) -> None:
    """Refuse a group with a live apply job, or one whose last apply was not seen
    to succeed. The caller holds the ledger lock."""
    if dup := holders(root, repo, limit):
        raise eph.Refused(f"group {limit} already has an apply job: {', '.join(dup)}; "
                          "nothing was launched")
    if hold := _read_hold(root, _hold_path(root, repo, limit)):
        raise eph.Refused(
            f"the outcome of {hold['job']}'s apply on {hold['limit']} is UNKNOWN and it may still be "
            "running; nothing was launched. Check its forge run and the target, then a lead or the "
            f"administrator runs: {_clear_command(hold['job'])}")


def _take(root, rec) -> None:
    """Hold the group for this apply. The caller holds the ledger lock."""
    path = _hold_path(root, rec["repo"], rec["limit"])
    if _read_hold(root, path):
        raise eph.Refused(f"group {rec['limit']} is held by an earlier apply")
    eph._write_record(root, path, dict(job=rec["name"], item=rec.get("item"), repo=rec["repo"],
                                       head=rec["head"], limit=rec["limit"], tags=rec["tags"],
                                       at=time.time()))


def _settle(root, rec) -> None:
    """The dispatcher reported this job's apply as finished and successful."""
    with eph.lock(root):
        path = _hold_path(root, rec["repo"], rec["limit"])
        hold = _read_hold(root, path)
        if hold and hold["job"] == rec["name"]:
            path.unlink()


def _command(pid) -> str | None:
    """The command line of a process, "" when there is none, None when unreadable."""
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return done.stdout.strip() if done.stdout.strip() or done.returncode == 1 else None


def clear(root, job, *, actor, reason, dry_run=False) -> dict:
    """Free the group `job` holds. Names the job, not the group, so a late clear
    cannot lift the hold of a newer apply. The caller proved authority."""
    reason = (reason or "").strip()
    if not reason or len(reason) > 500:
        raise eph.Refused("--clear-apply needs --reason, 1 to 500 characters: what was checked")
    with eph.lock(root):
        rec = eph.read(root, job) or {}
        path = None
        if rec.get("repo") and rec.get("limit"):
            path = _hold_path(root, rec["repo"], rec["limit"])
        else:
            # The job record is gone; the hold still names its job.
            for found in sorted(p for p in _holds(root).glob("*.json") if len(p.stem) == 64):
                try:
                    if (_read_hold(root, found) or {}).get("job") == job:
                        path = found
                except eph.Refused:
                    continue
        hold = _read_hold(root, path) if path else None
        if not hold or hold["job"] != job:
            raise eph.Refused(f"{job} holds no group")
        if rec.get("state") in (eph.LAUNCHING, eph.LIVE, eph.ENDING):
            raise eph.Refused(f"{job} is still live; let it end or --stop it first")
        # The process can outlive its pane. A reused number is another command.
        if running(rec) and (line := _command(rec["apply_run"]["pid"])) != "" and (
                line is None or "--run-apply" in line):
            raise eph.Refused(f"{job}'s apply process {rec['apply_run']['pid']} is still running "
                              "or unreadable; the group stays held")
        if not dry_run:
            # The audit is on disk before the hold goes: a crash keeps the hold.
            eph._write_record(root, path.with_name(f"cleared-{job}.json"),
                              dict(hold, cleared_by=actor, reason=reason, cleared_at=time.time()))
            path.unlink()
        return hold


def running(rec) -> bool:
    """The sequence is executing now. It can wait hours on a queued forge run
    without one transcript write, which must not read as an idle job."""
    run = rec.get("apply_run") or {}
    return run.get("state") == "running" and eph._pid_alive(run.get("pid"))


def report_refusal(rec, verdict) -> str:
    state = (rec.get("apply_run") or {}).get("state")
    if not rec.get("apply_attended") or verdict in ("blocked", "failed") or state == "passed":
        return ""
    return "this apply has no verified successful run; report --verdict blocked with the stopped step"


def evidence(rec) -> str:
    """What st itself observed, for the item. Independent of the agent's words,
    and present on every ending, including a job that died part way."""
    if not rec.get("apply_attended"):
        return ""
    scope = f"Apply {rec['repo']} {rec['head']} {rec['limit']}/{rec['tags']}"
    run = rec.get("apply_run")
    if not run:
        return scope + ": not started"
    if run["state"] == "running":
        state = f"UNKNOWN, interrupted at {run['step']}; inspect the target before any new request"
    else:
        state = run["state"] + (f": {run['reason']}" if run.get("reason") else "")
    if run["step"] == "apply" and "apply" not in run["observed"]:
        state += (f"\nNo new apply job starts on {rec['limit']} until a lead or the administrator has "
                  f"checked the outcome and runs: {_clear_command(rec['name'])}")
    return "\n".join([f"{scope}: {state}", *(f"{step}: {text}" for step, text in run["observed"].items())])


def _update(root, name, **fields):
    with eph.lock(root):
        rec = eph.read(root, name)
        rec["apply_run"].update(fields)
        eph.write(root, rec, _apply_update=True)


def run(root, name, *, load, forge_url, invoke=subprocess.run) -> str:
    """Execute the job's one recorded request, once. `load` returns the current
    [ephemeral.apply] table, or raises."""
    with eph.lock(root):
        rec = eph.read(root, name)
        if not rec or rec.get("job") != "apply" or not rec.get("apply_attended") or rec.get("uid_binding"):
            raise eph.Refused("not an attended apply job")
        if "apply_run" in rec:
            raise eph.Refused("this apply was already started; it is never run twice")
        rec["apply_run"] = dict(state="running", pid=os.getpid(), started_at=time.time(),
                                step="start", observed={})
        eph.write(root, rec, _apply_update=True)
    observed = {}

    def admit(step):
        # The operator can stop the job, switch the setting off or protect the
        # group while a rehearsal runs. The next step must see that.
        table = load()
        if not table.get("attended"):
            raise eph.Refused(f"attended apply was switched off before {step}")
        if why := scope_refusal(rec["limit"], rec["tags"], table):
            raise eph.Refused(why)
        # One lock for the check and the hold: a job stopped in between would
        # free its group to a new job and then still apply.
        with eph.lock(root):
            current = eph.read(root, name) or {}
            if current.get("state") not in (eph.LAUNCHING, eph.LIVE) or current.get("result"):
                raise eph.Refused(f"job ended before {step}")
            if step == "apply":
                _take(root, rec)
            current["apply_run"].update(step=step)
            eph.write(root, current, _apply_update=True)

    def observe(step, output):
        if step == "scope and hold check":
            return
        text = " | ".join(line.strip() for line in output.splitlines() if line.strip())
        if not text:
            # Exit 0 without a result is not a rehearsal anyone has read.
            raise eph.Refused(f"{step} returned no result; outcome UNKNOWN")
        # The dispatcher prints its verdict and recap last, a probe its answer first.
        observed[step] = text[-_BOUND:] if step in ("rehearsal", "apply") else text[:_BOUND]
        _update(root, name, observed=dict(observed))
        if step == "apply":
            _settle(root, rec)

    try:
        table = load()
        policy = dict(dispatcher=table["dispatcher"], verify=table["verify"],
                      **({"guard": table["guard"]} if "guard" in table else {}))
        env = {key: os.environ[key] for key in _ENV if key in os.environ}
        env.update(ST_AGENT=table.get("agent") or name, APPLY_REPO=rec["repo"], FORGE_URL=forge_url,
                   APPLY_PREFLIGHT_REPO=table["preflight_repo"], APPLY_ANNOUNCE_TO=rec["administrator"])
        # Unset keeps the dispatcher's own directory, which manual runs share.
        if "lock_dir" in table:
            env["APPLY_LOCK_DIR"] = table["lock_dir"]
        scope = ["--limit", rec["limit"], "--tags", rec["tags"], "--ref", rec["head"]]
        recap = sequence(rec, policy, env=env, cwd=Path(rec["workspace"]), invoke=invoke,
                         verify_scope=scope, admit=admit, observe=observe)
    except BaseException as error:
        reason = str(error) if isinstance(error, eph.Refused) else f"outcome UNKNOWN ({type(error).__name__})"
        _update(root, name, state="stopped", reason=reason[:_BOUND])
        raise
    _update(root, name, state="passed", step="done")
    return recap
