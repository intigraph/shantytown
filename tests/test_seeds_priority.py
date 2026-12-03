"""Scheduling declarations cross child boundaries without demoting mutations."""
import json
import os
import subprocess
import sys

import pytest

from shantytown.query_identity import background_reads, sdk_subprocess_options
from shantytown.sd import SdTracker


@pytest.fixture(autouse=True)
def clean_priority(monkeypatch):
    monkeypatch.delenv('SEEDS_PRIORITY', raising=False)
    monkeypatch.delenv('QUIPU_PRIORITY', raising=False)


def child_priority(**kwargs):
    result = subprocess.run(
        [sys.executable, '-c', 'import os,json; print(json.dumps(os.getenv("SEEDS_PRIORITY")))'],
        capture_output=True, text=True, check=True, **sdk_subprocess_options(**kwargs))
    return json.loads(result.stdout)


def test_real_child_background_read_and_interactive_control():
    assert child_priority(read_operation='show') is None
    before = dict(os.environ)
    with background_reads():
        assert child_priority(read_operation='show') == 'background'
        assert child_priority() is None
    assert child_priority(read_operation='show') is None
    assert dict(os.environ) == before


def test_inherited_job_priority_keeps_reads_and_excludes_writes(monkeypatch):
    monkeypatch.setenv('SEEDS_PRIORITY', 'background')
    assert child_priority(read_operation='show') == 'background'
    with background_reads():
        assert child_priority() is None
    assert os.environ['SEEDS_PRIORITY'] == 'background'


@pytest.mark.real_store
@pytest.mark.parametrize('args,read', [
    (('show', 'item'), True), (('list',), True), (('where',), True),
    (('identity',), True), (('doctor',), True),
    (('comments', 'item'), True), (('comments', 'list', 'item'), True),
    (('msg', 'list'), True), (('msg', 'show', 'message'), True),
    (('create', 'title'), False), (('update', 'item'), False),
    (('close', 'item'), False), (('comment', 'item', 'text'), False),
    (('comments', 'add', 'item', 'text'), False),
    (('dep', 'add', 'item', 'other'), False), (('msg', 'read', 'message'), False),
])
@pytest.mark.parametrize('background', [False, True])
def test_sd_central_child_classification(monkeypatch, args, read, background):
    from contextlib import nullcontext
    from shantytown import actor_identity, advise_signing
    tracker = SdTracker(store='/synthetic/board')
    monkeypatch.setattr(tracker, 'prove_store', lambda: None)
    monkeypatch.setattr(actor_identity, 'config_environment', lambda: {})
    monkeypatch.setattr(advise_signing, 'mutation', lambda args: False)
    seen = []
    def run(cmd, **options):
        seen.append((options.get('env') or os.environ).get('SEEDS_PRIORITY'))
        return subprocess.CompletedProcess(cmd, 0, '[]', '')
    monkeypatch.setattr(subprocess, 'run', run)
    with background_reads() if background else nullcontext():
        tracker._bd_in(None, *args)
    assert seen == ['background' if background and read else None]
