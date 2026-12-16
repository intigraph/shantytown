"""Retention fixtures never name or delete a real state directory."""
import json
import os
import time
from pathlib import Path

import pytest

from shantytown import history_retention as r


def snapshot(root, **changes):
    return dict(schema='shantytown-retention-references/v1', complete=True,
                state_root=str(root), captured_at=time.time(), open_items=[], anchors=[], **changes)


def transcript(root, name, *, agent='tester', age=40, data=b'old transcript', duplicate=True):
    source = root / 'originals' / agent / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(data if duplicate else b'different original')
    dest = root / 'history' / agent / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    stamp = time.time() - age * 86400
    os.utime(dest, (stamp, stamp))
    manifest = root / 'history/manifest.tsv'
    with manifest.open('a') as stream:
        stream.write(f'now\t{agent}\tcodex\t{name}\t{len(data)}\t{source}\n')
    return dest, source


def setup_pair(root):
    old, source = transcript(root, 'old.jsonl')
    newest, _ = transcript(root, 'new.jsonl', age=1)
    return old, source, newest


def selected(report):
    return {Path(row['path']).name for row in report['files'] if row['action'] == 'would-remove'}


def test_age_dry_run_keeps_newest_and_does_not_write(tmp_path):
    old, source, newest = setup_pair(tmp_path)
    before = {p: p.read_bytes() for p in (old, source, newest)}
    report = r.plan(tmp_path, snapshot(tmp_path), observe=lambda: set())
    assert selected(report) == {'old.jsonl'}
    assert report['reclaimable_bytes'] == old.stat().st_size
    assert all(p.read_bytes() == data for p, data in before.items())
    assert not list(tmp_path.rglob('*.lock'))


def test_size_cap_can_remove_young_duplicate_but_reports_floor(tmp_path):
    old, _, newest = setup_pair(tmp_path)
    os.utime(old, (time.time()-10, time.time()-10))
    os.utime(newest, None)
    report = r.plan(tmp_path, snapshot(tmp_path), max_bytes=0, observe=lambda: set())
    assert selected(report) == {'old.jsonl'}
    assert report['over_cap_bytes'] == newest.stat().st_size


@pytest.mark.parametrize('fault', ['none', 'incomplete', 'stale', 'future', 'wrong-root', 'missing-comments'])
def test_unknown_reference_coverage_never_selects(tmp_path, fault):
    setup_pair(tmp_path)
    refs = snapshot(tmp_path)
    if fault == 'none': refs = None
    if fault == 'incomplete': refs['complete'] = False
    if fault == 'stale': refs['captured_at'] -= 61
    if fault == 'future': refs['captured_at'] += 5
    if fault == 'wrong-root': refs['state_root'] = str(tmp_path/'other')
    if fault == 'missing-comments': refs['open_items'] = [{'id': 'x'}]
    result = r.plan(tmp_path, refs)
    assert result['coverage'] == 'unknown'
    assert not selected(result)


@pytest.mark.parametrize('reference', ['basename', 'source', 'anchor'])
def test_open_comment_and_anchor_protection(tmp_path, reference):
    old, source, _ = setup_pair(tmp_path)
    refs = snapshot(tmp_path)
    if reference == 'anchor': refs['anchors'] = [{'id': 'x', 'agent': 'tester', 'text': ''}]
    else: refs['open_items'] = [{'id': 'x', 'text': 'comment cites '+(old.name if reference == 'basename' else str(source))}]
    assert not selected(r.plan(tmp_path, refs, max_bytes=0))


@pytest.mark.parametrize('fault', ['gone', 'different', 'unknown', 'link', 'hardlink'])
def test_only_copy_and_unsafe_files_are_kept(tmp_path, fault):
    old, source, _ = setup_pair(tmp_path)
    if fault == 'gone': source.unlink()
    if fault == 'different': source.write_bytes(b'changed')
    if fault == 'unknown': (tmp_path/'history/manifest.tsv').unlink()
    if fault == 'link': old.unlink(); old.symlink_to(source)
    if fault == 'hardlink': os.link(old, tmp_path/'extra')
    assert not selected(r.plan(tmp_path, snapshot(tmp_path), observe=lambda: set()))
    assert old.exists()


def test_source_mapping_uses_agent_and_basename(tmp_path):
    old, source, _ = setup_pair(tmp_path)
    transcript(tmp_path, old.name, agent='other', duplicate=False)
    assert old.name in selected(r.plan(tmp_path, snapshot(tmp_path)))
    source.unlink()
    assert not any(row['action'] == 'would-remove' and row['agent'] == 'tester'
                   for row in r.plan(tmp_path, snapshot(tmp_path))['files'])


def test_scrubbed_derivative_protected_by_raw_citation(tmp_path):
    old, _, newest = setup_pair(tmp_path)
    folder = tmp_path/'history-scrubbed/tester';folder.mkdir(parents=True)
    for path in (old, newest):
        target = folder/path.name; target.write_bytes(b'scrubbed')
        os.utime(target, (path.stat().st_mtime, path.stat().st_mtime))
    refs = snapshot(tmp_path)
    refs['open_items'] = [{'id':'x', 'text':str(old)}]
    assert not selected(r.plan(tmp_path, refs))


def test_terminal_catalog_live_or_unknown_holder_keeps_cache(tmp_path):
    agent = 'eph-task-abcdef'
    home = tmp_path/'settings/codex'/('agent-'+agent)
    catalog = home/'cache/remote_plugin_catalog';catalog.mkdir(parents=True)
    (tmp_path/'ephemeral').mkdir()
    ledger = tmp_path/'ephemeral'/f'{agent}.json'
    ledger.write_text(json.dumps(dict(name=agent, state='done', harness='codex')))
    for name, age in [('old', 40), ('new', 1)]:
        path=catalog/name;path.write_bytes(b'cache')
        stamp=time.time()-age*86400;os.utime(path,(stamp,stamp))
    assert selected(r.plan(tmp_path,snapshot(tmp_path),observe=lambda:set())) == {'old'}
    assert not selected(r.plan(tmp_path,snapshot(tmp_path),observe=lambda:{str(home)}))
    ledger.write_text('{}')
    assert not selected(r.plan(tmp_path,snapshot(tmp_path),observe=lambda:set()))


def test_apply_only_fixture_duplicate_and_refreshes_citations(tmp_path):
    old, source, newest = setup_pair(tmp_path)
    result = r.apply(tmp_path,lambda:snapshot(tmp_path),observe=lambda:set())
    assert not old.exists() and source.exists() and newest.exists()
    assert result['removed_bytes'] == len(b'old transcript')
    assert any(row['action']=='removed' for row in result['files'])


@pytest.mark.parametrize('change', ['reference', 'source', 'inventory', 'stale'])
def test_apply_races_keep_candidate(tmp_path, change):
    old, source, newest = setup_pair(tmp_path)
    calls = []
    def refreshed():
        calls.append(1)
        refs = snapshot(tmp_path)
        if len(calls) >= 2:
            if change=='reference': refs['open_items']=[{'id':'x','text':old.name}]
            if change=='source': source.write_bytes(b'changed')
            if change=='inventory': old.write_bytes(b'late transcript append')
            if change=='stale': refs['captured_at']-=61
        return refs
    result = r.apply(tmp_path,refreshed,observe=lambda:set())
    assert old.exists() and newest.exists()
    assert result['removed_bytes']==0


def test_cli_unknown_is_nonzero_and_dry_run_report(tmp_path,capsys):
    setup_pair(tmp_path)
    assert r.main(['--state-root',str(tmp_path),'--dry-run']) == 2
    result=json.loads(capsys.readouterr().out)
    assert result['coverage']=='unknown' and not selected(result)


def test_symlinked_parent_is_refused(tmp_path):
    folder=tmp_path/'actual';folder.mkdir()
    alias=tmp_path/'alias';alias.symlink_to(folder,target_is_directory=True)
    with pytest.raises(r.Refused): r.plan(alias,snapshot(alias))


@pytest.mark.parametrize('cite_kind', ['uuid', 'directory', 'relative', 'encoded'])
def test_citation_forms_keep_transcript(tmp_path, cite_kind):
    name='rollout-2026-12-01T00-00-00-11111111-2222-3333-4444-555555555555.jsonl'
    old, _ = transcript(tmp_path,name)
    transcript(tmp_path,'new.jsonl',age=1)
    token={'uuid':'11111111-2222-3333-4444-555555555555',
           'directory':str(old.parent), 'relative':str(old.relative_to(tmp_path)),
           'encoded':str(old).replace('/', '%2F')}[cite_kind]
    refs=snapshot(tmp_path);refs['open_items']=[{'id':'x','text':token}]
    assert not selected(r.plan(tmp_path,refs))


def test_catalog_unknown_process_inspection_keeps_cache(tmp_path, monkeypatch):
    from shantytown.codex_retention import Refused
    from shantytown import ephemeral_codex_retention as custody
    agent='eph-task-abcdef'
    catalog=tmp_path/'settings/codex'/('agent-'+agent)/'cache/remote_plugin_catalog'
    catalog.mkdir(parents=True)
    for name in ('one','two'): (catalog/name).write_text('cache')
    (tmp_path/'ephemeral').mkdir()
    (tmp_path/'ephemeral'/f'{agent}.json').write_text(json.dumps(dict(name=agent,state='done',harness='codex')))
    def denied(*args): raise Refused('unreadable process')
    monkeypatch.setattr(custody,'held',denied)
    assert not selected(r.plan(tmp_path,snapshot(tmp_path),max_bytes=0))


def test_catalog_apply_keeps_newest_even_after_creating_lock(tmp_path):
    agent='eph-task-abcdef'
    catalog=tmp_path/'settings/codex'/('agent-'+agent)/'cache/remote_plugin_catalog'
    catalog.mkdir(parents=True)
    (tmp_path/'ephemeral').mkdir()
    (tmp_path/'ephemeral'/f'{agent}.json').write_text(json.dumps(dict(name=agent,state='done',harness='codex')))
    old=catalog/'old';old.write_bytes(b'old')
    new=catalog/'new';new.write_bytes(b'new')
    stamp=time.time()-40*86400;os.utime(old,(stamp,stamp))
    result=r.apply(tmp_path,lambda:snapshot(tmp_path),max_bytes=0,observe=lambda:set())
    assert not old.exists() and new.exists()
    assert result['removed_bytes']==3 and result['over_cap_bytes']==3
