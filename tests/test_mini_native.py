"""Exercise the installed Quipu and Seeds contracts with a scratch controller."""
import json
import os
import subprocess

import pytest

from shantytown import cli, config, ephemeral, mini_dispatch as mini, plate_publish
from shantytown.events import FilesEvents
from test_ephemeral import NOW, _st, store  # noqa: F401


@pytest.mark.skipif(os.getenv('RUN_NATIVE_MINI') != '1', reason='requires quipu and sd with UNBOUND support')
def test_held_proposal_survives_report_and_recovery(store, monkeypatch, tmp_path):
    root, _, launched = store
    directory = tmp_path / 'files'
    directory.mkdir(mode=0o700)
    graph = 'https://seeds.local/project/scratch'
    owner = dict(graph=graph, mini_directory=str(directory))
    owners = tmp_path / 'owners.json'
    owners.write_text(json.dumps(dict(version=1, owners=dict(scratch=owner))))
    owners.chmod(0o600)
    monkeypatch.setenv('QUIPU_MINI_OWNERS', str(owners))
    with (root / 'shantytown.toml').open('a') as stream:
        stream.write(f"""
[ephemeral.mini]
enabled = true
owner = "scratch"
directory = {json.dumps(str(directory))}
writable = ["{graph}", "{graph}#seeds-provenance"]
merge = "held"
""")

    calls = []
    run = subprocess.run

    def trace(argv, *args, **kwargs):
        if argv[:2] == ['quipu', 'mini']:
            calls.append(argv[2])
            assert argv[2] in ('register', 'status', 'list')
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'run', trace)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    assert launched
    (rec,) = ephemeral.records(root)
    name = rec['name']
    binding = json.loads(plate_publish.plate_path(root, name).read_text())['mini']
    assert binding['base'] == 'UNBOUND'

    def sd(*args):
        # Inherited server and project settings must never route a fixture write home.
        env = dict(HOME=str(tmp_path), PATH=os.environ['PATH'], USER='fixture')
        return json.loads(run(
            ['sd', '--mini', binding['file'], '--mini-descriptor', binding['descriptor'],
             '--graph', graph, '--json', *args], cwd=tmp_path, env=env,
            text=True, stdout=subprocess.PIPE, check=True).stdout)

    proposal = sd('create', 'Local proposal')
    assert proposal['base_cut'] == 'UNBOUND'
    result, _ = ephemeral.finish(
        root, name, 'done', 'finished', 'report', now=NOW,
        persist_event=FilesEvents(root / 'events').persist, comment=lambda *a: None,
        schedule_teardown=lambda n: None)
    assert result['result']['verdict'] == 'done'
    journal = json.loads((root / 'minis' / name / 'journal.json').read_text())
    assert journal['phase'] == 'held-unbound'
    assert journal['selected_head'] == dict(binding['identity'], tx=proposal['tx'])
    assert journal['status']['state']['mini_fenced'] is False

    (row,) = mini.registrations('scratch')
    assert row['state'] == 'unbound' and row['entry']['name'] == name
    assert mini.recover(root, config.load(root).ephemeral.mini, live=set()) == []
    assert any(item['id'] == proposal['id'] for item in sd('list')['issues'])
    assert calls == ['register', 'status', 'list', 'list']
