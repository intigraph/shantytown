"""Checkpoint delivery and launch-time capture policy for agent hooks."""
import hashlib
import json
import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import capture_router, config


def _context(root, agent, channel, item_id="", read_item=None):
    cfg = config.load(root)
    if cfg.source_warning:
        raise ValueError("capture policy unavailable")
    if cfg.capture is None:
        return None
    if item_id:
        if read_item is None:
            from .deployment import deployment_default
            if (deployment_default(root, "SHANTY_BACKEND") or "files") == "files":
                from .files import FilesTracker
                tracker = FilesTracker(Path(root) / "items")
            else:
                from .precompact import _tracker
                tracker = _tracker(Path(root))
            read_item = tracker.get
        item = read_item(item_id)
        if item.id != item_id:
            raise ValueError("capture item mismatch")
    else:
        from .stop_event import _plate_reader
        item = _plate_reader(Path(root), require_complete=True, owners=[agent])(agent)
    labels = tuple(item.labels) if item is not None else ()
    return capture_router.Context(cfg.capture, agent, channel, labels)


def environment(root, agent, item_id=""):
    if not root:
        return {}
    try:
        ctx = _context(root, agent, "session", item_id)
        if ctx is None:
            return {}
        name = capture_router.level(ctx)
        destination = capture_router.resolve(ctx)
    except Exception:
        name, destination = None, "spool"
    return {"SHANTY_CAPTURE_LEVEL": name or "unknown",
            "SHANTY_CAPTURE_DESTINATION": destination}


def _receipt(row):
    return (f"checkpoint held at level {row['level']} on {row['host']}, "
            f"{row['utc']}, sha256 {row['sha256']}")


def _directory(root, item):
    return Path(root) / "checkpoints" / hashlib.sha256(item.encode()).hexdigest()


def retain(root, agent, channel, read_item, item, body):
    """Return (local receipt, optional shared comment). Persist before disclosure."""
    try:
        ctx = _context(root, agent, channel, item, read_item)
        if ctx is None or capture_router.resolve(ctx) == "quipu":
            return None, body
        name = capture_router.level(ctx)
        pointer = name in ctx.policy.pointer_levels
    except Exception:
        name, pointer = None, False

    if name is None:
        print("ATTENTION: checkpoint routing unknown, retaining locally", file=sys.stderr)
    row = dict(item=item, agent=agent, channel=channel, level=name or "unknown",
               host=socket.gethostname(), utc=datetime.now(timezone.utc).isoformat(),
               sha256=hashlib.sha256(body.encode()).hexdigest(), body=body)
    directory = _directory(root, item)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=directory, delete=False) as stream:
        path = Path(stream.name)
        try:
            json.dump(row, stream)
            stream.close()
            os.replace(path, path.with_suffix(".json"))
        finally:
            path.unlink(missing_ok=True)
    receipt = _receipt(row)
    return receipt, receipt if pointer else None


def receipts(root, agent, item, *, runtime=False):
    """Only intact local records count toward a cycle. Never return their bodies."""
    for path in _directory(root, item).glob("*.json"):
        try:
            row = json.loads(path.read_text())
            if (row["item"] == item and row["agent"] == agent
                    and (row["channel"] == "runtime") == runtime
                    and hashlib.sha256(row["body"].encode()).hexdigest() == row["sha256"]):
                yield dict(author=agent if not runtime else "", created_at=row["utc"],
                           text=_receipt(row))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue


def is_pointer(text):
    return isinstance(text, str) and bool(re.fullmatch(
        r"checkpoint held at level .+ on [^,]+, [^,]+, sha256 [0-9a-f]{64}", text))


def evidence(root, agent, item, comments, *, runtime=False):
    # A shared pointer can outlive the local file. Only the file proves custody.
    shared = [c for c in comments or []
              if not isinstance(c, dict) or not is_pointer(c.get("text"))]
    return [*shared, *receipts(root, agent, item, runtime=runtime)]
