"""Serial admission is driven by receipts, never by approval alone."""
import json
from subprocess import CompletedProcess

import pytest

from shantytown import pr_auto_merge as auto, serial_landing as serial
from test_pr_auto_merge import Forge, HEAD
from test_ephemeral import store  # noqa: F401

MERGE = 'b' * 40
REPO = 'intigraph/quipu'


def snapshot(pr=7, head=HEAD):
    return dict(repo=REPO, branch='main', complete=True, merge_sha=MERGE,
                deployed_sha=MERGE, queued=[], armed=[],
                stable=True, hold=False,
                order=[dict(pr=pr, head=head, rank='1')])


@pytest.mark.parametrize('fault', ['queued', 'armed', 'unserved', 'watch', 'hold',
                                 'incomplete', 'missing-queue'])
def test_second_or_unserved_or_unwatched_approval_never_arms(fault):
    proof = snapshot()
    if fault in ('queued', 'armed'):
        proof[fault] = [dict(pr=8, head='c'*40)]
    elif fault == 'unserved': proof['deployed_sha'] = 'c'*40
    elif fault == 'watch': proof['stable'] = False
    elif fault == 'hold': proof['hold'] = True
    elif fault == 'incomplete': proof['complete'] = False
    elif fault == 'missing-queue': proof.pop('queued')
    assert serial.decision(REPO, 7, HEAD, proof)


def test_phase_one_does_not_require_rank_or_structured_watch():
    proof = snapshot()
    proof.pop('order')
    assert serial.decision(REPO, 7, HEAD, proof) is None


@pytest.mark.parametrize('proof', [None, {}, [], {'queued': []}])
def test_unknown_snapshot_is_not_an_empty_queue(proof):
    assert serial.decision(REPO, 7, HEAD, proof)


def test_retained_reservation_blocks_concurrent_empty_queue_observations(tmp_path):
    calls = []
    def effect():
        calls.append(7)
        raise TimeoutError('reply lost')
    with pytest.raises(TimeoutError):
        serial.admit(tmp_path, REPO, 7, HEAD, read=lambda _: snapshot(), perform=effect)
    proof = snapshot(8, 'c'*40)
    result = serial.admit(tmp_path, REPO, 8, 'c'*40, read=lambda _: proof,
                          perform=lambda: calls.append(8))
    assert result[0] == 'approved-waiting'
    assert calls == [7]
    assert serial.pending(tmp_path) == [dict(pr=7, head=HEAD), dict(pr=8, head='c'*40)]


def test_watch_clear_releases_exact_previous_merge_and_advances_rank(tmp_path):
    calls = []
    serial.admit(tmp_path, REPO, 7, HEAD, read=lambda _: snapshot(),
                 perform=lambda: calls.append(7) or ('auto-merge', 'armed'))
    proof = snapshot(8, 'c'*40)
    proof['merge_sha'] = proof['deployed_sha'] = 'd'*40
    proof['previous'] = dict(pr=7, head=HEAD, state='merged', merge_sha='d'*40)
    assert serial.admit(tmp_path, REPO, 8, 'c'*40, read=lambda _: proof,
                        perform=lambda: calls.append(8) or ('auto-merge', 'armed'))[0] == 'auto-merge'
    assert calls == [7, 8]


def test_false_or_foreign_terminal_record_cannot_release_unknown_reservation(tmp_path):
    serial.admit(tmp_path, REPO, 7, HEAD, read=lambda _: snapshot(),
                 perform=lambda: ('auto-merge', 'armed'))
    proof = snapshot(8, 'c'*40)
    proof['repo'] = 'other/repo'
    proof['previous'] = dict(pr=7, head=HEAD, state='closed-unmerged')
    assert serial.admit(tmp_path, REPO, 8, 'c'*40, read=lambda _: proof,
                        perform=lambda: pytest.fail('must not arm'))[0] == 'approved-waiting'


def test_other_repositories_and_preview_do_not_create_reservations(tmp_path):
    assert serial.admit(tmp_path, 'o/n', 7, HEAD, read=None,
                        perform=lambda: ('auto-merge', 'normal'))[0] == 'auto-merge'
    assert not list(tmp_path.iterdir())
    assert serial.admit(tmp_path, REPO, 7, HEAD, read=lambda _: snapshot(),
                        perform=lambda: pytest.fail('preview effect'), dry_run=True)[0] == 'dry-run'
    assert serial.pending(tmp_path) == []
    assert not list(tmp_path.iterdir())


class QuipuForge(Forge):
    def __init__(self):
        super().__init__()
        self.info.update(changed_files=1)
        self.info['base']['sha'] = MERGE
    def gh(self, path):
        if path.endswith('/files?per_page=100'):
            return [dict(filename='src/ordinary.rs', status='modified')]
        return super().gh(path.replace('repos/'+REPO, 'repos/o/n'))
    def run(self, argv, **kw):
        answer = super().run(argv, **kw)
        if argv[1:3] == ['api', 'graphql']:
            data = json.loads(answer.stdout)
            data['data']['repository']['nameWithOwner'] = REPO
            return CompletedProcess(argv, 0, json.dumps(data), '')
        return answer


@pytest.mark.parametrize('fault', ['queued', 'unserved', 'watch', 'clear'])
def test_real_shared_review_arm_checks_serial_proof_before_gh_merge(tmp_path, fault):
    f = QuipuForge()
    proof = snapshot()
    if fault == 'queued': proof['queued'] = [dict(pr=8, head='c'*40)]
    elif fault == 'unserved': proof['deployed_sha'] = 'c'*40
    elif fault == 'watch': proof['stable'] = False
    result = auto.arm(REPO, 7, HEAD, gh=f.gh, run=f.run, verdict={'approved': True},
                      root=tmp_path, serial_read=lambda _: proof)
    assert result[0] == ('auto-merge' if fault == 'clear' else 'approved-waiting')
    assert len(f.calls) == (1 if fault == 'clear' else 0)


def test_waiting_head_does_not_reenter_drain_without_manual_go(store, tmp_path, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    root, panes, launched = store
    serial.admit(root, REPO, 7, HEAD, read=None, perform=lambda: pytest.fail('no proof'))
    path = tmp_path / 'events.jsonl'
    path.write_text('')
    monkeypatch.setattr(cli, '_gh_json', lambda _: [])
    monkeypatch.setattr(cli, '_drain_event_pr_stale', lambda _, **kw: '')
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a: pytest.fail('manual go required'))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert not launched


@pytest.mark.parametrize('fault', ['clear', 'queued', 'armed', 'missing-arms', 'unserved', 'young', 'stale',
                                 'ambiguous', 'moved', 'hold', 'partial', 'credential', 'restart', 'rounding', 'future'])
def test_existing_machine_reader_contract(tmp_path, monkeypatch, fault):
    if fault in ("armed", "missing-arms"):
        monkeypatch.setenv("SHANTY_SERIAL_AUTO_ENQUEUE", "1")
    home = tmp_path
    credential = home / '.config/aegis/pushgateway_password'
    credential.parent.mkdir(parents=True)
    credential.write_text('fixture-only' if fault != 'credential' else '')
    monkeypatch.setenv('QUIPU_SERVER', 'http://service.example')
    monkeypatch.setenv('SHANTY_SERIAL_METRICS_URL', 'http://metrics.example')
    monkeypatch.setenv('ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE', str(credential))
    monkeypatch.setenv('SHANTY_SERIAL_HOLD_FILE', str(home / '.local/state/quipu-merge-hold'))
    if fault == 'hold':
        hold = home / '.local/state/quipu-merge-hold'
        hold.parent.mkdir(parents=True)
        hold.write_text('operator hold')
    clock = 10000
    def gh(path):
        if path.endswith('/commits/main'): return dict(sha=MERGE)
        return [dict(number=6, merged_at='now', merge_commit_sha=MERGE,
                     head=dict(sha='e'*40), base=dict(ref='main', repo=dict(full_name=REPO)))]
    reads = []
    metrics = []
    def get(url, **kw):
        if url.endswith('/metrics'):
            return dict(process_start_time_seconds=clock-100 if fault=='young' else clock-3000)
        if url.endswith('/version'):
            reads.append(url)
            return dict(git_sha='c'*40 if fault == 'unserved' or fault == 'moved' and len(reads)>1 else MERGE)
        timestamp_query = 'timestamp%28' in url
        if not timestamp_query:
            metrics.append(url)
        rows = [dict(metric=dict(job='quipu'), value=[clock+0.0005 if fault=='rounding' else clock+10 if fault=='future' else clock,
                    str((clock-100 if fault=='stale' else clock) if timestamp_query else (clock-100 if fault=='young' or fault=='restart' and len(metrics)>1 else clock-3000))])]
        if fault == 'ambiguous': rows *= 2
        return dict(status='success', data=dict(resultType='vector', result=rows))
    def run(argv, **kw):
        nodes = [dict(pullRequest=dict(number=8, headRefOid='c'*40))] if fault=='queued' else []
        return CompletedProcess(argv, 0, json.dumps(dict(data=dict(repository=dict(
            nameWithOwner=REPO, pullRequests=dict(totalCount=1, pageInfo=dict(hasNextPage=False),
                nodes=[dict(number=9, headRefOid=HEAD, autoMergeRequest={"enabledAt": "now"})]
                if fault == "armed" else []),
            mergeQueue=dict(entries=dict(nodes=nodes, totalCount=len(nodes),
            pageInfo=dict(hasNextPage=fault=='partial'))))))), '')
    if fault in ('missing-arms', 'stale', 'ambiguous', 'moved', 'partial', 'credential', 'restart', 'future'):
        with pytest.raises(ValueError):
            serial.machine_read(gh=gh, run=run, get=get, now=lambda: clock, home=home,
                                        witness=dict(git_sha=MERGE, since=clock-2500, start=clock-3000))
    else:
        proof = serial.machine_read(gh=gh, run=run, get=get, now=lambda: clock, home=home,
                                        witness=dict(git_sha=MERGE, since=clock-2500, start=clock-3000))
        assert (serial.decision(REPO, 7, HEAD, proof) is None) == (fault in ('clear', 'rounding'))


def test_waiting_head_cannot_arm_later_without_manual_go(tmp_path):
    assert serial.admit(tmp_path, REPO, 7, HEAD, read=None,
                        perform=lambda: pytest.fail('unknown'))[0] == 'approved-waiting'
    assert serial.admit(tmp_path, REPO, 7, HEAD, read=lambda _: snapshot(),
                        perform=lambda: pytest.fail('manual go required'))[0] == 'approved-waiting'


def test_waiting_event_is_settled_without_retry(store, tmp_path, monkeypatch):
    from shantytown import cli, pr_events as pe
    from test_ephemeral import _st
    root, panes, launched = store
    ev = dict(event_id=pe.event_id(REPO, 7, HEAD, 'auto-merge'), repo=REPO,
              pr=7, head=HEAD, job='auto-merge', reason='review-satisfied', item=None)
    path = tmp_path / 'events.jsonl'
    path.write_text(json.dumps(ev)+'\n')
    monkeypatch.setattr(cli, '_gh_json', lambda _: [])
    monkeypatch.setattr(cli, '_drain_event_pr_stale', lambda _, **kw: '')
    calls = []
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a: calls.append(a) or
                        ('approved-waiting', 'manual go required'))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(calls) == 1
    assert pe.settled(root)[ev['event_id']]['outcome'] == 'approved-waiting'
    assert not launched


def test_recent_restart_hidden_by_previous_scrape_must_not_arm(tmp_path, monkeypatch):
    # Current serving process restarted at 9990 (age 10 seconds). Prometheus
    # has not scraped it yet and still holds its previous process sample at9980.
    clock, actual_start, last_scrape, old_start = 10000, 9990, 9980, 7000
    merge='b'*40
    password=tmp_path/'password';password.write_text('fixture-only')
    monkeypatch.setenv('QUIPU_SERVER','http://service.example')
    monkeypatch.setenv('SHANTY_SERIAL_METRICS_URL','http://metrics.example')
    monkeypatch.setenv('ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE',str(password))
    monkeypatch.setenv('SHANTY_SERIAL_HOLD_FILE',str(tmp_path/'no-hold'))
    def gh(path):
        if path.endswith('/commits/main'):return {'sha':merge}
        return [dict(number=6,merged_at='now',merge_commit_sha=merge,head={'sha':'e'*40},base={'ref':'main','repo':{'full_name':serial.REPO}})]
    def get(url,**kwargs):
        if url.endswith('/version'):return {'git_sha':merge}
        return {'status':'success','data':{'resultType':'vector','result':[{'metric':{'job':'quipu'},'value':[clock,str(last_scrape if 'timestamp%28' in url else old_start)]}]}}
    def run(*args,**kwargs):
        return CompletedProcess([],0,json.dumps({'data':{'repository':{'nameWithOwner':serial.REPO,'mergeQueue':{'entries':{'nodes':[],'totalCount':0,'pageInfo':{'hasNextPage':False}}}}}}),'')
    assert actual_start>last_scrape and clock-actual_start<35*60
    proof=serial.machine_read(gh=gh,run=run,get=get,now=lambda:clock)
    assert serial.decision(serial.REPO,7,'a'*40,proof) is not None, 'fresh process wrongly admitted from preceding scrape: '+repr(proof)


def test_machine_witness_is_saved_before_waiting_and_reused_for_new_head(tmp_path):
    calls = []
    witness = dict(git_sha=MERGE, since=1000, start=100)
    def first(prior):
        assert prior is None
        proof = snapshot()
        proof.update(stable=False, witness=witness)
        return proof
    assert serial.admit(tmp_path, REPO, 7, HEAD, read=None, machine=first,
                        perform=lambda: pytest.fail('initial observation cannot arm'))[0] == 'approved-waiting'
    def later(prior):
        assert prior == witness
        proof = snapshot(8, 'c'*40)
        proof['witness'] = prior
        return proof
    assert serial.admit(tmp_path, REPO, 8, 'c'*40, read=None, machine=later,
                        perform=lambda: calls.append(8) or ('auto-merge', 'armed'))[0] == 'auto-merge'
    assert calls == [8]


@pytest.mark.parametrize('direct_start', [None, 9990])
def test_same_sha_restart_with_existing_witness_must_not_arm(tmp_path, monkeypatch, direct_start):
    # Current serving process restarted at 9990 (age 10 seconds). Prometheus
    # has not scraped it yet and still holds its previous process sample at9980.
    clock, actual_start, last_scrape, old_start = 10000, 9990, 9980, 7000
    merge='b'*40
    password=tmp_path/'password';password.write_text('fixture-only')
    monkeypatch.setenv('QUIPU_SERVER','http://service.example')
    monkeypatch.setenv('SHANTY_SERIAL_METRICS_URL','http://metrics.example')
    monkeypatch.setenv('ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE',str(password))
    monkeypatch.setenv('SHANTY_SERIAL_HOLD_FILE',str(tmp_path/'no-hold'))
    def gh(path):
        if path.endswith('/commits/main'):return {'sha':merge}
        return [dict(number=6,merged_at='now',merge_commit_sha=merge,head={'sha':'e'*40},base={'ref':'main','repo':{'full_name':serial.REPO}})]
    def get(url,**kwargs):
        if url.endswith('/version'):return {'git_sha':merge}
        if url.endswith('/metrics'):return {'process_start_time_seconds':direct_start}
        return {'status':'success','data':{'resultType':'vector','result':[{'metric':{'job':'quipu'},'value':[clock,str(last_scrape if 'timestamp%28' in url else old_start)]}]}}
    def run(*args,**kwargs):
        return CompletedProcess([],0,json.dumps({'data':{'repository':{'nameWithOwner':serial.REPO,'mergeQueue':{'entries':{'nodes':[],'totalCount':0,'pageInfo':{'hasNextPage':False}}}}}}),'')
    assert actual_start>last_scrape and clock-actual_start<35*60
    proof=serial.machine_read(gh=gh,run=run,get=get,now=lambda:clock, witness=dict(git_sha=merge,start=old_start,since=7500))
    assert serial.decision(serial.REPO,7,'a'*40,proof) is not None, 'fresh process wrongly admitted from preceding scrape: '+repr(proof)


@pytest.mark.parametrize('body, expected', [
    (b'# TYPE process_start_time_seconds gauge\nprocess_start_time_seconds 7000\n', 7000),
    (b'process_start_time_seconds 7000\nprocess_start_time_seconds 9990\n', None),
    (b'# no current identity\n', None),
    (b'x' * (1024*1024+1), None),
])
def test_direct_process_parser_is_bounded_and_unambiguous(monkeypatch, body, expected):
    import io
    def open_request(request, **kw):
        assert request.get_header('Cache-control') == 'no-cache'
        assert request.get_header('Authorization') is None
        return io.BytesIO(body)
    monkeypatch.setattr(serial.urllib.request, 'urlopen', open_request)
    if expected is None:
        with pytest.raises(ValueError):
            serial._http_json('http://service.example/metrics')
    else:
        assert serial._http_json('http://service.example/metrics')['process_start_time_seconds'] == expected


class RankedForge(QuipuForge):
    def __init__(self):
        super().__init__()
        self.info.update(mergeable_state="clean")
        self.info["head"]["ref"] = "feature"
        self.issue_comments = [dict(body="APPROVE at head " + HEAD,
                                    author_association="MEMBER", created_at="2026-01-01T00:00:00Z")]
        self.after = "queue"
        self.events = []
        self.bucket = "pass"

    def gh(self, path):
        if path.endswith("/events?per_page=100"):
            return self.events
        if path.endswith("/files?per_page=100"):
            return self.changed
        return super().gh(path)

    def run(self, argv, **kw):
        if argv[1:3] == ["pr", "checks"]:
            assert "--required" in argv
            return CompletedProcess(argv, 0, json.dumps([dict(bucket=self.bucket)]), "")
        return super().run(argv, **kw)

    def inspect(self, row, base):
        return serial.candidate(row, base, gh=self.gh, run=self.run,
                                priority=lambda _: 1, verdict=lambda *_: {})


@pytest.mark.parametrize("fault,reason", [
    ("clear", "enqueued"), ("hold", "operator hold"), ("request", "REQUEST CHANGES"),
    ("new", "head changed"), ("dirty", "not CLEAN"), ("release", "release PR"),
    ("rename", ".github"), ("pending", "checks not green"), ("dequeued", "dequeued"),
    ("busy", "queued"), ("unknown", "UNKNOWN"), ("late", "operator hold"),
])
def test_ranked_pass_uses_shared_exact_head_arm(tmp_path, monkeypatch, fault, reason):
    monkeypatch.setenv("SHANTY_SERIAL_AUTO_ENQUEUE", "1")
    forge = RankedForge()
    proof = snapshot()
    logs = []

    def arm(row, selected=None):
        return auto.arm(REPO, row["pr"], row["head"], root=tmp_path, gh=forge.gh, run=forge.run,
                        verdict={"approved": True}, serial_read=lambda _: proof,
                        serial_selected=selected)

    assert arm(dict(pr=7, head=HEAD))[0] == "approved-waiting"
    assert not forge.calls
    if fault == "hold":
        forge.info["labels"] = [{"name": "hold"}]
    if fault == "request":
        forge.issue_comments.append(dict(body="REQUEST CHANGES at head " + HEAD,
                                         author_association="MEMBER", created_at="2026-01-02T00:00:00Z"))
    if fault == "new":
        forge.info["head"]["sha"] = "d" * 40
    if fault == "dirty":
        forge.info["mergeable_state"] = "dirty"
    if fault == "release":
        forge.info["head"]["ref"] = "release-please--main"
    if fault == "rename":
        forge.changed[0].update(status="renamed", previous_filename=".github/config")
    if fault == "pending":
        forge.bucket = "pending"
    if fault == "dequeued":
        forge.events.append(dict(event="removed_from_merge_queue", commit_id=HEAD))
    if fault == "busy":
        proof["queued"] = [dict(pr=7, head=HEAD)]
    if fault == "unknown":
        proof = None

    def inspect(row, base):
        key = forge.inspect(row, base)
        if fault == "late":
            forge.info["labels"] = [{"name": "hold"}]
        return key

    for _ in range(2):
        serial.drain(tmp_path, machine=lambda _: proof, inspect=inspect, arm=arm, log=logs.append)
    assert any(f"#{7}@{HEAD}" in line and reason in line for line in logs), logs
    assert len(forge.calls) == int(fault == "clear")
    if forge.calls:
        assert forge.calls[0][-2:] == ["--match-head-commit", HEAD]


@pytest.mark.parametrize("second,expected", [((0, 3), 8), ((1, 1), 8), ((1, 2), 7), (None, None)])
def test_rank_by_priority_then_age_then_number_or_abort(tmp_path, monkeypatch, capsys, second, expected):
    monkeypatch.setenv("SHANTY_SERIAL_AUTO_ENQUEUE", "1")
    calls = []
    for pr in (8, 7):
        serial.admit(tmp_path, REPO, pr, HEAD, read=None, perform=lambda: pytest.fail("early arm"))

    def inspect(row, base):
        if row["pr"] == 7:
            return 1, 2, 7
        if second is None:
            raise TimeoutError()
        return *second, 8

    serial.drain(tmp_path, machine=lambda _: snapshot(), inspect=inspect,
                 arm=lambda row, _: calls.append(row["pr"]) or ("enqueued", "ok"))
    assert calls == ([] if expected is None else [expected])
    if second is None:
        assert capsys.readouterr().out.count("inspect PR #8: TimeoutError") == 2


@pytest.mark.parametrize("mode", ["none", "non-author"])
def test_empty_event_stream_drains_retained_approval(store, tmp_path, monkeypatch, capsys, mode):
    import subprocess
    from types import SimpleNamespace
    from shantytown import cli, work_item, pr_events as pe
    from test_ephemeral import _st

    root, _, launched = store
    forge = RankedForge()
    if mode == "none":
        forge.issue_comments = []
    stream = tmp_path / "events.jsonl"
    stream.write_text("")
    for head in (HEAD, "d" * 40):
        event = dict(event_id=pe.event_id(REPO, 7, head, "auto-merge"), repo=REPO, pr=7,
                     head=head, job="auto-merge", item="it-1", reason="review-satisfied")
        pe.settle(root, event, "approved-waiting", 1)
    serial.admit(root, REPO, 7, HEAD, read=None, perform=lambda: pytest.fail("no proof"))
    monkeypatch.setenv("SHANTY_SERIAL_AUTO_ENQUEUE", "1")
    monkeypatch.setattr(serial, "machine_read", lambda **kw: snapshot())
    monkeypatch.setattr(cli, "_gh_json", forge.gh)
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **kw: mode)
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda _: (SimpleNamespace(verdict_graph="graph"), None))
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **kw: {"approved": mode != "none"})
    monkeypatch.setattr(cli, "_drain_event_job_item", lambda *_: "it-1")
    monkeypatch.setattr(work_item, "exact", lambda *_: SimpleNamespace(priority=1))
    original = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: forge.run(argv, **kw)
                        if argv[0] == "gh" else original(argv, **kw))
    assert _st(root, "--drain-events", str(stream)) == cli.OK
    assert f"serial-landing {REPO}#7@{HEAD} enqueued" in capsys.readouterr().out
    assert len(forge.calls) == 1 and not launched
    settled = pe.settled(root)
    current = settled[pe.event_id(REPO, 7, HEAD, "auto-merge")]
    assert current["outcome"] == "admitted" and "MQ_1" in current["detail"]
    assert settled[event["event_id"]]["outcome"] == "approved-waiting"


@pytest.mark.parametrize("fault,reason", [
    ("missing", "missing reader coordinates: SHANTY_SERIAL_HOLD_FILE"),
    ("unmatched", "no matching merged PR for main"),
    ("external", "ValueError"),
])
def test_drain_machine_failure_is_bounded_and_retains_heads(tmp_path, monkeypatch, capsys, fault, reason):
    from shantytown import cli
    from types import SimpleNamespace

    monkeypatch.setenv("SHANTY_SERIAL_AUTO_ENQUEUE", "1")
    monkeypatch.setenv("QUIPU_SERVER", "https://service.example")
    monkeypatch.setenv("SHANTY_SERIAL_METRICS_URL", "https://metrics.example")
    monkeypatch.setenv("ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE", "private-path")
    if fault != "missing":
        monkeypatch.setenv("SHANTY_SERIAL_HOLD_FILE", str(tmp_path / "hold"))
    for pr in (7, 8):
        serial.admit(tmp_path, REPO, pr, HEAD, read=None, perform=lambda: pytest.fail("arm"))
    waiting = serial.pending(tmp_path)

    def gh(path):
        if fault == "missing":
            pytest.fail("unexpected forge read")
        if fault == "external":
            raise ValueError("private-path\n" + "secret" * 1000)
        if path.endswith("/commits/main"):
            return dict(sha=MERGE)
        assert path.endswith(f"/commits/{MERGE}/pulls?per_page=100")
        return []

    monkeypatch.setattr(cli, "_gh_json", gh)
    cli._drain_serial(SimpleNamespace(root=tmp_path, dry_run=False))
    assert capsys.readouterr().out.splitlines() == [
        f"serial-landing {REPO}#{pr}@{HEAD} skipped: UNKNOWN (machine: {reason})"
        for pr in (7, 8)
    ]
    assert serial.pending(tmp_path) == waiting


@pytest.mark.parametrize("mode,blocked", [("none", False), ("non-author", True), ("unknown", True)])
def test_serial_review_waiver_never_clears_a_veto(mode, blocked):
    forge = RankedForge()
    forge.issue_comments = []

    def inspect():
        return serial.candidate(dict(pr=7, head=HEAD), snapshot()["merge_sha"], gh=forge.gh,
                                run=forge.run, priority=lambda _: 1, verdict=lambda *_: {},
                                review_mode=lambda: mode)

    assert (inspect() == "no ephemeral approval") == blocked
    forge.issue_comments.append(dict(body="REQUEST CHANGES at head " + "d" * 40,
                                     author_association="MEMBER", created_at="2026-01-02T00:00:00Z"))
    assert inspect() == "outstanding REQUEST CHANGES"
