"""On a watch BREACH: hand the pre-approved revert to exactly one triage job.

# arming: called only by watch_runner when a run ends in BREACH. It executes no
# revert itself. The runner is an unattended unit and holds no production
# authority; the revert runs in the triage job, through the normal lanes
# (incident rollback or a pin PR) with their receipts. "Pre-approved" means the
# job needs no further human approval, not that it skips the lane.

The breach config names the work item to report on, the `st` executable, and
the revert: a bounded description of what to undo and how, plus the reference
of its approval. Both are checked when the runner config loads, so a watch
cannot be armed without a pre-approved revert.

Exactly once per run. Before anything is sent, an intent file is written to
the run's state directory; the outcome file is written after. A later call
that finds the outcome returns it. One that finds an intent with no outcome
does NOTHING and reports UNKNOWN: the earlier attempt may have commented or
spawned, so a retry could duplicate the triage job. A recorded failure is
final too. Deleting both files is the operator's explicit retry.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from .files import write_json_atomic
from .watch_program import WatchRefused

ITEM = re.compile(r'[a-z][a-z0-9]*-[a-z0-9][a-z0-9.]{0,63}')
MAX_REVERT_CHARS = 2000
COMMAND_TIMEOUT_S = 120


class BreachConfig:
    FIELDS = {'item', 'st', 'revert'}

    def __init__(self, value):
        if not isinstance(value, dict) or set(value) != self.FIELDS:
            raise WatchRefused('exact breach config required: item, st, revert')
        if not isinstance(value['item'], str) or not ITEM.fullmatch(value['item']):
            raise WatchRefused('breach item id required')
        if not isinstance(value['st'], str) or not value['st'].startswith('/'):
            raise WatchRefused('absolute st path required')
        revert = value['revert']
        if not isinstance(revert, dict) or set(revert) != {'how', 'approval'}:
            raise WatchRefused('pre-approved revert required: how, approval')
        how, approval = revert['how'], revert['approval']
        if not isinstance(how, str) or not how.strip() or len(how) > MAX_REVERT_CHARS:
            raise WatchRefused('bounded revert description required')
        if not isinstance(approval, str) or not approval.strip() or len(approval) > 256:
            raise WatchRefused('revert approval reference required')
        self.item, self.st = value['item'], value['st']
        self.how, self.approval = how.strip(), approval.strip()


def brief(report: dict, config: BreachConfig) -> str:
    result = report['result']
    return '\n'.join([
        f"WATCH BREACH: run {report['run_id']} (deployment receipt {report['deployment_receipt']}).",
        f"Safety {result['safety']}; reasons: {', '.join(result['reasons']) or 'none'}.",
        f"Samples {report['samples']} of {report['grid']}; full result in the watch state directory.",
        '',
        f"PRE-APPROVED REVERT (approval: {config.approval}):",
        config.how,
        '',
        'Execute it through the normal lane (incident rollback or a pin PR) with its receipts.',
        'Pre-approved means no further human approval is needed, not that the lane is skipped.',
        'Then verify the breached metrics recover and report the outcome on this item.',
    ])


def _command(argv, runner):
    try:
        done = runner(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return {'rc': None, 'error': type(error).__name__}
    return {'rc': done.returncode, 'tail': (done.stdout or '')[-400:] + (done.stderr or '')[-400:]}


def handle(state_dir: Path, report: dict, config: BreachConfig, *,
           runner=subprocess.run) -> dict:
    intent = state_dir / 'breach-intent.json'
    outcome = state_dir / 'breach-outcome.json'
    if outcome.exists():
        return json.loads(outcome.read_text())
    if intent.exists():
        return {'state': 'UNKNOWN', 'item': config.item,
                'reason': 'an earlier attempt left an intent without an outcome; not retried'}
    write_json_atomic(intent, {'run_id': report['run_id'], 'item': config.item})
    text = brief(report, config)
    with tempfile.NamedTemporaryFile('w', dir=state_dir, prefix='breach-brief-',
                                     suffix='.txt', delete=False) as handle_file:
        handle_file.write(text + '\n')
    comment = _command([config.st, 'work', 'item', 'comment', config.item,
                        '--file', handle_file.name], runner)
    spawn = None
    if comment['rc'] == 0:
        spawn = _command([config.st, 'agent', 'spawn', '--ephemeral', '--job', 'triage',
                          '--item', config.item], runner)
    state = ('SPAWNED' if spawn and spawn['rc'] == 0
             else 'COMMENT_FAILED' if comment['rc'] != 0 else 'SPAWN_FAILED')
    result = {'state': state, 'item': config.item, 'approval': config.approval,
              'comment': comment, 'spawn': spawn, 'brief': handle_file.name}
    write_json_atomic(outcome, result)
    return result
