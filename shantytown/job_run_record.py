"""Opt-in observation of a finished job through Camayoc's governed writer."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess

from .job_profiles import KINDS

log = logging.getLogger(__name__)
MAX_PINNED_START = 131072


def _evidence(entry):
    """Hash only this run's exact signed JSONL lines in append order."""
    directory = os.environ.get("SHUTTLE_STATE_DIR") or Path.home() / ".local/state/shuttle"
    name = entry["run"]
    needle = name.encode("ascii")
    digest = hashlib.sha256()
    state = started = None
    steps = []
    with (Path(directory) / "runs.jsonl").open("rb") as stream:
        for line in stream:
            if needle not in line:
                continue
            event = json.loads(line)
            if event.get("run") != name:
                continue
            if (event["definition"] != entry["definition"] or not event["signature"]
                    or event.get("definition_digest") != entry.get("definition_digest")
                    or event.get("definition_version") != entry.get("definition_version")):
                raise ValueError("inconsistent Shuttle identity")
            if event["type"] == "start" and started is None:
                started, state = event["at"], event["state"]
                start_line = line.rstrip(b"\r\n").decode("utf-8")
            elif event["type"] == "transition" and started and event["from"] == state:
                steps.append(event["step"])
                state = event["to"]
            else:
                raise ValueError("inconsistent Shuttle history")
            digest.update(line)
    if not started or not steps or steps != entry["steps"] or state != entry["state"]:
        raise ValueError("incomplete Shuttle history")
    return started, "sha256:" + digest.hexdigest(), start_line


def command(rec, entry):
    kind = rec["job"]
    if kind not in KINDS or entry["run"] != rec["name"] or entry.get("error"):
        raise ValueError("unknown job or run")
    profile = rec.get("agent_type")
    agent = profile["agentType"] if profile is not None else "st:" + kind
    if agent != "st:" + kind:
        raise ValueError("mismatched profile")
    head = ((rec.get("end_publication") or {}).get("head") or rec.get("head")
            or rec.get("worktree_base_sha"))
    turns = rec.get("terminal_turns")
    if turns is None:
        turns = rec["turns"]
    duration = Decimal(str(rec["result"]["at"])) - Decimal(str(rec["spawned_at"]))
    if (not duration.is_finite() or duration < 0 or type(turns) is not int or turns < 0
            or not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", head or "")):
        raise ValueError("invalid duration, turns or head")
    started, digest, start_line = _evidence(entry)
    ns = os.environ.get("SHUTTLE_ENTITY_NS", "urn:shuttle:")
    fields = {
        "run-id": ns + "run:" + rec["name"], "job-kind": kind, "agent-type": agent,
        "workflow": entry["definition"], "workflow-version": entry.get("definition_version", "1"),
        "state": entry["state"], "item": rec["item"], "repo": rec["repo"], "head-sha": head,
        "verdict": rec["result"]["verdict"], "turns": str(turns), "duration": format(duration, "f"),
        "shuttle-digest": digest, "started-at": started,
    }
    if entry.get("definition_digest"):
        if len(start_line) > MAX_PINNED_START:
            log.warning("workflow-run skipped: signed start exceeds %d characters", MAX_PINNED_START)
            return None
        fields["definition-digest"] = entry["definition_digest"]
        # A failed write may already have committed. Negotiate before writing.
        help_text = subprocess.run(
            ["cy", "record", "workflow-run", "--help"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
        if re.search(r"(?<![\w-])--pinned-start(?![\w-])", help_text):
            fields["pinned-start"] = start_line
    if not all(isinstance(v, str) and v.strip() for v in fields.values()):
        raise ValueError("incomplete job")
    return ["cy", "record", "workflow-run", "--json",
            *(f"--{key}={value}" for key, value in fields.items())]


def observe(rec, entry, save):
    """Called under the per-run lock. Never hold the fleet lock during cy."""
    if os.environ.get("SHANTY_RECORD_JOB_RUNS") != "1" or "workflow_record" in entry:
        return
    try:
        argv = command(rec, entry)
        if argv is None:
            return
        # A killed reporter can race teardown. Fence before the subprocess so
        # a lost response cannot cause a second, differently attributed write.
        entry["workflow_record"] = "unconfirmed"
        save(entry)
        reply = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=True)
        receipt = json.loads(reply.stdout)
        expected = os.environ.get("SHUTTLE_ENTITY_NS", "urn:shuttle:") + "run:" + rec["name"]
        if receipt["iri"] != expected or receipt["status"] not in ("recorded", "unchanged"):
            raise ValueError("unconfirmed receipt")
        entry["workflow_record"] = receipt["status"]
        save(entry)
    except Exception as exc:
        # No child diagnostics, arguments, private summaries or signing material.
        log.warning("workflow-run %s unconfirmed (%s)", rec.get("name"), type(exc).__name__)
