"""Per-job harness session id, model and token usage for the ephemeral ledger.

Captured once, when the job's result is first written (its report, or a forced
teardown). Reading never fails the ending: an unreadable or absent transcript is
recorded as ``state: "unknown"`` with the reason, never as zero usage.

Where the transcripts are:
- codex jobs: the job's own ``CODEX_HOME``, ``<root>/settings/codex/agent-<job>/sessions``,
  and ``$XDG_STATE_HOME/shantytown/codex/<job>/sessions`` (the durable link the
  Remote Control daemon makes), filtered to rollouts whose ``session_meta`` cwd is
  the job workspace. Ephemeral jobs write only to the first; reading only the
  second recorded every codex job as UNKNOWN (aegis-n27d.8.1, 267 of 267 codex
  jobs in the 2026-12 ledger).
- claude jobs: ``~/.claude/projects/<encoded workspace>/*.jsonl``. Each job has
  its own workspace, so this directory is the job's alone.

``counting_version`` on the record names how the totals were counted. Records
without it (version 1) summed every Claude transcript line's usage, which counts
one API message once per content block; version 2 counts each message once.
Old records are left as written, so a reader must check the field.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import time

MAX_SESSIONS = 8
_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
           "output_tokens", "reasoning_output_tokens", "total_tokens")


def _codex_meta(path: Path) -> tuple[str | None, str | None, str | None, int]:
    """(session id, cwd, last model, turns) from a codex rollout.

    Codex writes one ``turn_context`` record per turn, so their count is the
    transcript's turn count. Zero means none was observed, never "no turns"."""
    sid = cwd = model = None
    turns = 0
    started = set()
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if ('"session_meta"' not in line and '"turn_context"' not in line
                    and '"task_started"' not in line):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            payload = rec.get("payload") if isinstance(rec, dict) else None
            if not isinstance(payload, dict):
                continue
            if rec.get("type") == "session_meta":
                sid = payload.get("id") if isinstance(payload.get("id"), str) else sid
                cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else cwd
            elif rec.get("type") == "turn_context":
                turns += 1
                if isinstance(payload.get("model"), str):
                    model = payload["model"]
            elif rec.get("type") == "event_msg" and payload.get("type") == "task_started":
                turn = payload.get("turn_id")
                if isinstance(turn, str) and turn:
                    started.add(turn)
    # The newest turn can start before its context has flushed.
    return sid, cwd, model, max(turns, len(started))


def _claude_model(path: Path) -> str | None:
    model = None
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"model"' not in line:
                continue
            try:
                msg = (json.loads(line).get("message") or {})
            except (ValueError, AttributeError):
                continue
            if isinstance(msg, dict) and isinstance(msg.get("model"), str):
                model = msg["model"]
    return model


def _codex_bases(rec: dict, state_base: Path, root) -> list[Path]:
    bases = []
    if root is not None:
        bases.append(Path(root) / "settings" / "codex" / f"agent-{rec['name']}" / "sessions")
    bases.append(state_base / "shantytown" / "codex" / rec["name"] / "sessions")
    return bases


def recent_transcript(rec, root, cutoff):
    """Check job-specific rollout mtimes without parsing a growing transcript."""
    from .stats import _claude_project_dir

    if not rec.get("workspace"):
        return False
    if rec["harness"] == "codex":
        state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
        paths = (path for base in _codex_bases(rec, state, root)
                 for path in base.glob("*/*/*/*.jsonl"))
    elif rec["harness"] == "claude":
        base = Path.home() / ".claude" / "projects" / _claude_project_dir(str(rec["workspace"]))
        paths = base.glob("*.jsonl")
    else:
        return False
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_size and cutoff < info.st_mtime:
            return True
    return False


def _codex_sessions(rec, state_base, root):
    workspace = rec["workspace"]
    seen = set()
    for base in _codex_bases(rec, state_base, root):
        for path in sorted(base.glob("*/*/*/*.jsonl")):
            real = path.resolve()
            if real in seen:        # the durable link can name the same file
                continue
            seen.add(real)
            sid, cwd, model, turns = _codex_meta(path)
            if cwd == str(workspace):
                yield sid or path.stem, model, path, turns


def live_codex_turns(rec, root):
    """Read only rollout metadata, even when the first usage event is pending."""
    if not rec.get("workspace"):
        return None
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    try:
        counts = [turns for _, _, _, turns in _codex_sessions(rec, state, root)]
    except (OSError, ValueError, RuntimeError):
        return None
    return sum(counts) if counts and len(counts) <= MAX_SESSIONS and all(counts) else None


def claude_transcripts(rec: dict, home: Path, transcript_roots=None) -> list[Path]:
    """The Claude transcripts of the job's own workspace, each session once."""
    from .stats import _claude_project_dir, distinct_transcripts
    if not rec.get("workspace"):
        return []
    project = _claude_project_dir(str(rec["workspace"]))
    return sorted(distinct_transcripts(
        path for base in transcript_roots or [home / ".claude" / "projects"]
        for path in sorted((Path(base) / project).glob("*.jsonl"))))


def _sessions(rec: dict, home: Path, state_base: Path, root=None, transcript_roots=None):
    from .harness import get as harness_get
    harness, workspace = rec.get("harness"), rec.get("workspace")
    if not workspace or harness not in ("claude", "codex"):
        raise LookupError(f"usage capture does not support harness {harness!r}")
    reader = harness_get(harness)
    if harness == "codex":
        for sid, model, path, turns in _codex_sessions(rec, state_base, root):
            yield sid, model, reader.read_usage(path), turns
    else:
        yield from _claude_sessions(claude_transcripts(rec, home, transcript_roots))


def _claude_sessions(paths):
    """Each API message counts once in the whole job, not once per file.

    A resumed session starts a new transcript that carries the earlier
    conversation's messages, ids and usage included, so the same message can
    appear in two files of one job. It belongs to the oldest file holding it."""
    from .harness import Usage, claude_message_usages, usage_from_messages
    ordered = sorted(paths, key=_mtime_order)
    # Read every file before deciding ownership: a request id seen alone in an
    # older file may be tied to its message id only by a newer one.
    aliases, read = {}, {}
    for path in ordered:
        try:
            read[path] = claude_message_usages(path, aliases)
        except OSError:
            read[path] = None
    owned, per_path = set(), {}
    for path in ordered:
        messages = read[path]
        if messages is None:
            per_path[path] = None
            continue
        # Line-position keys (no id) are per file and never shared. Keys that
        # a later file tied together collapse here, the last record winning.
        canonical = {}
        for key, usage in messages.items():
            key = aliases.get(key, key) if isinstance(key, str) else key
            canonical.pop(key, None)
            canonical[key] = usage
        per_path[path] = (bool(messages), [usage for key, usage in canonical.items()
                                           if key not in owned])
        owned.update(key for key in canonical if not isinstance(key, tuple))
    for path in paths:
        read = per_path.get(path)
        if read is None:
            usage = None
        else:
            # A resumed copy whose every message an older file already holds
            # observed usage: zero new tokens, not UNKNOWN.
            had_usage, usages = read
            usage = usage_from_messages(usages) or (Usage() if had_usage else None)
        yield path.stem, _claude_model(path), usage, None


def _mtime_order(path):
    try:
        return (path.stat().st_mtime_ns, path.name)
    except OSError:
        return (0, path.name)


def counting_version(rec: dict) -> int | None:
    """The counting a ledger record's usage totals were made with, for readers.

    A record without ``usage.counting_version`` predates the field: for a Claude
    job that is version 1, the line sum that counted each message once per
    content block (1.4x to 2.9x high per job on the Mac's records, so no single
    factor corrects it). Codex totals were never line sums, so an unversioned
    Codex record counts as the current version. None when the record has no
    usage dict at all."""
    usage = rec.get("usage") if isinstance(rec, dict) else None
    if not isinstance(usage, dict):
        return None
    version = usage.get("counting_version")
    if isinstance(version, int) and not isinstance(version, bool) and version >= 1:
        return version
    from .harness import USAGE_COUNTING_VERSION
    harness = rec.get("harness") or usage.get("harness")
    return 1 if harness == "claude" else USAGE_COUNTING_VERSION


def comparable_totals(rec: dict) -> bool:
    """True when the record's totals may be summed with what ``collect`` writes now."""
    from .harness import USAGE_COUNTING_VERSION
    return counting_version(rec) == USAGE_COUNTING_VERSION


def collect(rec: dict, *, home: Path | None = None, state_base: Path | None = None,
            now: float | None = None, root=None, transcript_roots=None) -> dict:
    home = Path(home) if home is not None else Path.home()
    state_base = Path(state_base) if state_base is not None else Path(
        os.environ.get("XDG_STATE_HOME", home / ".local" / "state"))
    from .harness import USAGE_COUNTING_VERSION
    out = {"captured_at": time.time() if now is None else now, "harness": rec.get("harness"),
           "counting_version": USAGE_COUNTING_VERSION}
    try:
        found = list(_sessions(rec, home, state_base, root, transcript_roots))
    except (LookupError, OSError, ValueError) as error:
        return dict(out, state="unknown", reason=str(error)[:200])
    if not found:
        return dict(out, state="unknown", reason="no transcript found for the job workspace")
    sessions, totals, unknown = [], dict.fromkeys(_FIELDS, 0), 0
    turn_counts = []
    for sid, model, usage, turns in found[:MAX_SESSIONS]:
        values = asdict(usage) if usage is not None else None
        session = {"id": sid, "model": model, "usage": values}
        if turns is not None:
            session["turns"] = turns
        turn_counts.append(turns)
        sessions.append(session)
        if values is None:
            unknown += 1
            continue
        for key in _FIELDS:
            totals[key] += values[key]
    # Transcript turns are reported only when every session counted at least
    # one and nothing was truncated; otherwise UNKNOWN (None), never zero.
    turns = (sum(turn_counts) if turn_counts and len(found) <= MAX_SESSIONS
             and all(isinstance(t, int) and t > 0 for t in turn_counts) else None)
    out["turns"] = turns
    if unknown == len(sessions):
        # A transcript with no usage record is UNKNOWN usage, never zero.
        return dict(out, state="unknown", reason="transcripts carry no usage record",
                    sessions=sessions, totals=None, truncated=len(found) > MAX_SESSIONS)
    return dict(out, state="known" if not unknown else "partial",
                sessions=sessions, totals=totals,
                truncated=len(found) > MAX_SESSIONS)


def _session_ids(usage):
    return {s.get("id") for s in usage.get("sessions") or () if isinstance(s, dict)}


def _recount_one(rec, *, home, state_base, now, root, transcript_roots):
    """(status, new usage or None) for one ledger record; reads, never writes."""
    from .harness import USAGE_COUNTING_VERSION
    usage = rec.get("usage")
    if not isinstance(usage, dict) or counting_version(rec) == USAGE_COUNTING_VERSION:
        return "current", None
    if usage.get("state") not in ("known", "partial") or not isinstance(usage.get("totals"), dict):
        return "no_totals", None
    new = collect(rec, home=home, state_base=state_base, now=now, root=root,
                  transcript_roots=transcript_roots)
    if new.get("state") == "unknown":
        return "no_transcript", None
    # Claude Code deletes transcripts after its cleanup period. A job whose
    # older session file is gone would recount lower and look like a fix, so
    # every session the first capture saw must still be there, in the same state.
    if (not _session_ids(usage) <= _session_ids(new) or new.get("state") != usage.get("state")
            or bool(new.get("truncated")) != bool(usage.get("truncated"))):
        return "transcripts_changed", None
    earlier = {"counting_version": counting_version(rec), "totals": usage["totals"],
               "captured_at": usage.get("captured_at")}
    return "recounted", dict(new, captured_at=usage.get("captured_at"), recounted_at=new["captured_at"],
                             earlier_counting=earlier)


def recount(root, *, apply: bool = False, home: Path | None = None,
            state_base: Path | None = None, now: float | None = None,
            transcript_roots=None) -> dict:
    """Recount ledger records of an earlier counting from their transcripts.

    Dry run unless ``apply``: every record is read and recounted, nothing is
    written. With ``apply`` each recounted record keeps its first totals under
    ``usage.earlier_counting`` and takes the current ``counting_version``, so a
    second run finds nothing to do. A record whose transcripts are gone, or no
    longer match what the first capture saw, is skipped and counted, never
    guessed. Claude transcripts are read from every folder of
    ``stats.claude_transcript_roots``, each session once. The transcripts are
    read outside the ledger lock, as at an ending; the write re-reads the
    record and keeps it if its usage changed meanwhile."""
    from . import ephemeral
    from .stats import claude_transcript_roots
    now = time.time() if now is None else now
    roots = claude_transcript_roots(home, transcript_roots)
    counts = {k: 0 for k in ("current", "no_totals", "no_transcript", "transcripts_changed",
                             "recounted", "raced")}
    rows, before, after = [], 0, 0
    for rec in ephemeral.records(root, include_archive=True):
        if not isinstance(rec.get("name"), str):
            continue
        status, new = _recount_one(rec, home=home, state_base=state_base, now=now, root=root,
                                   transcript_roots=roots)
        if new is not None and apply:
            with ephemeral.lock(root):
                current = ephemeral.read(root, rec["name"])
                if current is None or current.get("usage") != rec.get("usage"):
                    status, new = "raced", None
                else:
                    ephemeral.write(root, dict(current, usage=new))
        counts[status] += 1
        if status in ("recounted", "no_transcript", "transcripts_changed", "raced"):
            old = (rec["usage"].get("totals") or {}).get("total_tokens")
            fresh = new["totals"]["total_tokens"] if new else None
            rows.append({"name": rec["name"], "status": status,
                         "old_total": old, "new_total": fresh})
            if new is not None:
                before += old or 0
                after += fresh
    return {"applied": apply, "records": rows, "counts": counts,
            "recounted_old_total": before, "recounted_new_total": after}


def _limit_reset(error):
    from datetime import datetime
    import re

    reset = error.get("resets_at", error.get("reset_at"))
    if type(reset) in (float, int) and 0 < reset < 253402300800:
        return {"reset_at": reset}
    if not isinstance(reset, str):
        message = error.get("message")
        if not isinstance(message, str) or "try again at " not in message.lower():
            return {}
        reset = re.split("try again at ", message, flags=re.I)[-1].strip().rstrip(".")[:100]
    clean = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", reset).replace(" at ", " ")
    for fmt in (None, "%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p"):
        try:
            date = datetime.strptime(clean, fmt) if fmt else datetime.fromisoformat(clean)
            return {"reset_at": date.timestamp(), "reset_text": reset}
        except (ValueError, OverflowError, OSError):
            continue
    return {"reset_text": reset}


def codex_usage_limit(rec, root):
    """Return reset details (possibly empty) only for a terminal usage error."""
    if rec.get("harness") != "codex" or not rec.get("workspace"):
        return None
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    try:
        paths = {p.resolve() for base in _codex_bases(rec, state, root)
                 for p in base.glob("*/*/*/*.jsonl")}
        for path in sorted(paths, key=lambda p: p.stat().st_mtime_ns, reverse=True):
            # Every supervision pass visits every live job. Bound the read even
            # when a single tool response spans megabytes.
            with path.open("rb") as stream:
                meta = json.loads(stream.readline(256 * 1024))
                if (meta.get("type") != "session_meta"
                        or meta["payload"].get("cwd") != str(rec["workspace"])):
                    continue
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - 256 * 1024))
                lines = stream.read(256 * 1024).splitlines()
            for line in reversed(lines):
                event = json.loads(line)
                if event.get("type") == "turn_context":
                    return None
                if event.get("type") != "event_msg":
                    continue
                payload = event["payload"]
                if payload.get("type") in ("task_started", "turn_started", "turn_aborted"):
                    return None
                if payload.get("type") == "task_complete":
                    error = payload.get("error")
                    if isinstance(error, dict) and error.get("codex_error_info") == "usage_limit_exceeded":
                        return _limit_reset(error)
                    return None
            return None  # An older session cannot speak for the newest one.
    except (OSError, ValueError, RuntimeError, AttributeError, KeyError, TypeError):
        return None
    return None


def _print_recount(ledger, tokens, out):
    mode = "APPLIED" if ledger["applied"] else "DRY RUN (nothing written; --apply writes)"
    print(f"usage recount: {mode}", file=out)
    for row in ledger["records"]:
        old, new = row["old_total"], row["new_total"]
        ratio = f" {old / new:.2f}x" if old and new else ""
        print(f"  ledger {row['name']}: {row['status']} total {old} -> "
              f"{'UNKNOWN' if new is None else new}{ratio}", file=out)
    counts = ledger["counts"]
    print("ledger: " + ", ".join(f"{k} {v}" for k, v in counts.items())
          + f"; recounted total {ledger['recounted_old_total']} -> {ledger['recounted_new_total']}",
          file=out)
    if tokens["store"] == "absent":
        print("stats tokens: no store", file=out)
        return
    if tokens["store"] == "no_tokens_table":
        print("stats tokens: no tokens table", file=out)
        return
    if tokens["missing_columns"]:
        print("stats tokens: columns missing: would add "
              + ", ".join(tokens["missing_columns"]), file=out)
    for row in tokens["rows"]:
        new = "UNKNOWN" if row["new"] is None else f"in {row['new'][0]} out {row['new'][1]}"
        print(f"  tokens {row['session']} ({row['agent']}): {row['status']} "
              f"in {row['old'][0]} out {row['old'][1]} -> {new}", file=out)
    print("stats tokens: " + ", ".join(f"{k} {v}" for k, v in tokens["counts"].items()), file=out)


def main(argv=None) -> int:
    """`python -m shantytown.job_usage recount --root <shanty> [--apply] [--json]`."""
    import argparse
    import sys
    from .stats import claude_transcript_roots, recount_tokens
    parser = argparse.ArgumentParser(prog="shantytown.job_usage", description=recount.__doc__)
    parser.add_argument("cmd", choices=["recount"])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--apply", action="store_true",
                        help="write the recounted totals; without it nothing is written")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--transcript-root", action="append", type=Path, dest="transcript_roots",
                        help="a folder shaped like ~/.claude/projects to read transcripts from;"
                             " repeat for more (default: $SHANTY_CLAUDE_TRANSCRIPT_ROOTS,"
                             " else ~/.claude/projects)")
    args = parser.parse_args(argv)
    now = time.time()
    roots = claude_transcript_roots(None, args.transcript_roots)
    ledger = recount(args.root, apply=args.apply, now=now, transcript_roots=roots)
    tokens = recount_tokens(args.root, apply=args.apply, transcript_roots=roots)
    if args.json:
        print(json.dumps({"ledger": ledger, "stats_tokens": tokens}, sort_keys=True))
    else:
        _print_recount(ledger, tokens, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
