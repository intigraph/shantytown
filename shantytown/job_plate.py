"""Resolve a job's ledger binding without treating it as a board owner."""
import math
import time

from . import ephemeral
from .protocols import CouldNotLook


def current_item(root, name, tracker):
    try:
        record = ephemeral.read(root, name)
    except (OSError, ValueError) as error:
        raise CouldNotLook('job binding unreadable') from error
    if record is None:
        # Isolated job roots need not contain the controller ledger. Its
        # absence cannot prove the protected spawn binding is empty.
        raise CouldNotLook('job binding unavailable in this root')
    if not isinstance(record, dict) or record.get('name') != name:
        raise CouldNotLook('job binding identity differs')
    state = record.get('state')
    if state not in (ephemeral.LAUNCHING, ephemeral.LIVE, ephemeral.ENDING, ephemeral.DONE):
        raise CouldNotLook('job lifecycle state unreadable')
    if state in (ephemeral.ENDING, ephemeral.DONE):
        return None
    deadline = record.get('deadline')
    if deadline is not None:
        if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or not math.isfinite(deadline)):
            raise CouldNotLook('job deadline unreadable')
        if deadline <= time.time():
            return None
    seed = record.get('item')
    if not isinstance(seed, str) or not seed.strip():
        raise CouldNotLook('job has no readable seed binding')
    try:
        item = tracker.get(seed)
    except LookupError:
        return None
    if item.id != seed:
        raise CouldNotLook('job seed reply differs from binding')
    return None if item.status == 'closed' else item
