"""Synthetic one-session exports only. No native database, hook or harness."""
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess

import pytest

from scripts import history_agy as history

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
SESSION = history.Session('alpha', 'tester', 'conversation-1')
BODY = b'{"type":"user","message":{"content":"private-marker"}}\n'


def proof(body=BODY, revision=1):
    return history.Proof(SESSION, revision, len(body), hashlib.sha256(body).hexdigest())


@pytest.fixture
def paths(tmp_path):
    staging = tmp_path / 'scratch'
    raw = tmp_path / 'raw'
    staging.mkdir(mode=0o700)
    raw.mkdir(mode=0o700)
    source = staging / 'conversation-1.export'
    source.write_bytes(BODY)
    source.chmod(0o600)
    return source, raw, raw / 'agy/alpha/tester/conversation-1/1.snapshot'


def test_resume_after_teardown(paths):
    source, raw, target = paths
    (source.parent / 'unrelated.db').write_bytes(b'unrelated')
    result = history.retain(source.parent, raw, SESSION, proof())
    assert result == dict(harness='agy', status='retained', crew='alpha', agent='tester',
                          conversationId='conversation-1', revision=1, bytes=len(BODY),
                          sha256=proof().sha256)
    assert [p for p in raw.rglob('*') if p.is_file()] == [target]
    for path in raw.rglob('*'):
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
    inode = target.stat().st_ino
    assert history.retain(source.parent, raw, SESSION, proof()) == result
    assert target.stat().st_ino == inode
    shutil.rmtree(source.parent)
    assert history.status(raw, SESSION, proof()) == result
    source.parent.mkdir(mode=0o700)
    source.write_bytes(b'new')
    source.chmod(0o600)
    with pytest.raises(ValueError):
        history.retain(source.parent, raw, SESSION, proof(b'new'))
    assert history.retain(source.parent, raw, SESSION, proof(b'new', 2))['revision'] == 2
    assert history.status(raw, SESSION, proof()) == result
    assert target.read_bytes() == BODY
    target.write_bytes(BODY[:-1])
    assert history.status(raw, SESSION, proof())['status'] == 'UNKNOWN'


@pytest.mark.parametrize('change', [dict(crew='other'), dict(agent='other'),
                                    dict(conversation='other'), dict(agent='../escape')])
def test_wrong_binding(paths, change):
    source, raw, _ = paths
    foreign = replace(SESSION, **change)
    with pytest.raises(ValueError):
        history.retain(source.parent, raw, SESSION, replace(proof(), session=foreign))
    if change.get('agent') == '../escape':
        with pytest.raises(ValueError):
            history.retain(source.parent, raw, foreign, replace(proof(), session=foreign))
    assert not list(raw.iterdir())


@pytest.mark.parametrize('bad', [BODY[:-1], BODY + b'extra', b'x' * len(BODY)])
def test_unsealed_source(paths, bad):
    source, raw, target = paths
    source.write_bytes(bad)
    with pytest.raises(ValueError):
        history.retain(source.parent, raw, SESSION, proof())
    assert not list(target.parent.iterdir())
    assert history.status(raw, SESSION, proof())['status'] == 'UNKNOWN'


@pytest.mark.parametrize('entry', ['source', 'scratch', 'archive', 'crew', 'target'])
@pytest.mark.parametrize('fault', ['link', 'public'])
def test_unsafe_entry(paths, entry, fault):
    source, raw, target = paths
    history.retain(source.parent, raw, SESSION, proof())
    path = dict(source=source, scratch=source.parent, archive=raw,
                crew=raw / 'agy/alpha', target=target)[entry]
    if fault == 'link':
        original = path.rename(path.with_suffix('.original'))
        path.symlink_to(original)
    else:
        path.chmod(0o755 if path.is_dir() else 0o644)
    with pytest.raises((ValueError, OSError)):
        history.retain(source.parent, raw, SESSION, proof())
    if entry not in ('source', 'scratch'):
        assert history.status(raw, SESSION, proof())['status'] == 'UNKNOWN'


def test_interrupted_publication(paths, monkeypatch):
    source, raw, target = paths

    def interrupt(*args, **kwargs):
        raise OSError('interrupted')

    monkeypatch.setattr(history.os, 'replace', interrupt)
    with pytest.raises(OSError, match='interrupted'):
        history.retain(source.parent, raw, SESSION, proof())
    assert not list(target.parent.iterdir())


def test_native_request_cannot_trigger_sweep(tmp_path):
    codex = tmp_path / 'codex/tester'
    codex.mkdir(parents=True)
    (codex / 'rollout-test.jsonl').write_bytes(BODY)
    raw = tmp_path / 'raw'
    result = subprocess.run([SCRIPTS / 'st-history-capture.sh', '--agent', 'tester', '--agy'],
                            env=dict(PATH=os.environ['PATH'], HOME=str(tmp_path),
                                     ST_HISTORY_DIR=str(raw), ST_CODEX_ROOT=str(codex.parent)),
                            text=True, capture_output=True)
    assert result.returncode == 1
    assert 'harness=agy status=UNKNOWN captured=0' in result.stdout
    assert not raw.exists()


def test_raw_never_projected(paths, tmp_path):
    source, raw, _ = paths
    history.retain(source.parent, raw, SESSION, proof())
    clean, corpus = tmp_path / 'clean', tmp_path / 'corpus'
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), ST_HISTORY_DIR=str(raw),
               ST_HISTORY_SCRUBBED_DIR=str(clean), ST_HISTORY_CORPUS_DIR=str(corpus))
    for script in ('st-history-scrub.sh', 'st-history-corpus.sh'):
        result = subprocess.run([SCRIPTS / script], env=env, check=True, capture_output=True)
        assert b'private-marker' not in result.stdout + result.stderr
    assert not list(clean.rglob('*.jsonl'))
    assert not [p for p in corpus.rglob('*') if p.is_file()]
