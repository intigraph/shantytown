"""Creation advice and concrete duplicate/identity/write hazard controls."""
from copy import deepcopy
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest

from shantytown import pr_preflight as p


REPO = "example/project"
HEAD = "a" * 40
BASE = "b" * 40
OTHER = "c" * 40


def pull(number=1, files=("src/shared.py",), bead="project-abc", head=OTHER):
    return {"number": number, "state": "open", "title": "Existing work",
            "body": f"Bead: {bead}", "draft": False, "changed_files": len(files),
            "head": {"sha": head, "ref": f"other-{number}", "repo": {"full_name": REPO}},
            "base": {"sha": BASE, "ref": "main"},
            "file_rows": [{"filename": f} for f in files]}


class Forge:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.writes = []
        self.comments = []
        self.list_calls = 0
        self.race = None
        self.lost_response = False

    def __call__(self, path, body=None):
        if "/issues/99/comments" in path:
            self.comments.append(body)
            return {}
        if path.startswith(f"repos/{REPO}/labels?"):
            return []
        if body is not None:
            self.writes.append(body)
            if self.lost_response:
                raise p.Refused("lost response")
            return {"number": 99, "html_url": "https://github.com/example/project/pull/99",
                    "head": {"sha": HEAD}, "base": {"sha": BASE}}
        if path == f"repos/{REPO}":
            return {"id": 123, "full_name": REPO, "visibility": "private"}
        parsed = urlsplit(path)
        tail = parsed.path.removeprefix(f"repos/{REPO}/")
        query = parse_qs(parsed.query)
        if tail.startswith("git/ref/heads/"):
            return {"object": {"sha": HEAD if tail == "git/ref/heads/feature" else BASE}}
        if tail == "pulls":
            self.list_calls += 1
            if self.list_calls == 2 and self.race:
                self.race(self)
            page = int(query["page"][0])
            return deepcopy(self.rows[(page-1)*100:page*100])
        number = int(tail.split("/")[1])
        row = next(r for r in self.rows if r["number"] == number)
        if tail.endswith("/files"):
            page = int(query["page"][0])
            return deepcopy(row["file_rows"][(page-1)*100:page*100])
        return deepcopy(row)


@pytest.fixture
def candidate(monkeypatch):
    # These API orchestration cases use synthetic SHAs and no source checkout.
    # Real commit scanning is exercised by the scratch and publication suites.
    monkeypatch.setattr("shantytown.publication_text.commits", lambda *a, **kw: None)
    # CLI dispatch chooses the forge before candidate(), even in a local validation clone.
    real_git = p.git

    def fixture_git(checkout, *args):
        if args == ("remote", "get-url", "origin"):
            return f"https://github.com/{REPO}.git"
        return real_git(checkout, *args)

    monkeypatch.setattr(p, "git", fixture_git)
    value = {"head": HEAD, "head_ref": "feature", "base": BASE,
             "base_ref": "main", "files": ["src/shared.py"]}
    monkeypatch.setattr(p, "candidate", lambda *a: deepcopy(value))
    return value


def create(forge, decisions=(), **kw):
    return p.run("unused", REPO, "main", "project-new", "Concrete change",
                 "New work", list(decisions), create=True, api=forge, **kw)


def test_read_surfaces_file_and_family_overlap_and_disjoint(candidate):
    forge = Forge([pull(1), pull(2, ("other.py",), "project-new.3"),
                   pull(3, ("other.py",), "project-unrelated")])
    result = p.run("unused", REPO, "main", "project-new.2", "", "", [], api=forge)
    assert [(r["number"], r["files"], r["families"]) for r in result["overlaps"]] == [
        (1, ["src/shared.py"], []), (2, [], ["project-new"])]
    assert result["open_count"] == 3
    assert not forge.writes


def test_multi_hyphen_family_overlap_is_exact(candidate):
    rows = ["project-docs-page.3", "wt/project-docs-page-fix", "project-docs-other",
            "project-docs", "project-docs-pages", "my-project-docs-page"]
    forge = Forge([pull(n, ("other.py",), text) for n, text in enumerate(rows, 1)])
    result = p.run("unused", REPO, "main", "project-docs-page.2", "", "", [], api=forge)
    assert [(r["number"], r["families"]) for r in result["overlaps"]] == [
        (1, ["project-docs-page"]), (2, ["project-docs-page"])]


def test_single_hyphen_family_still_matches_a_suffixed_mention(candidate):
    forge = Forge([pull(1, ("other.py",), "wt/project-new-fix")])
    result = p.run("unused", REPO, "main", "project-new.2", "", "", [], api=forge)
    assert [r["families"] for r in result["overlaps"]] == [["project-new"]]


def test_disjoint_positive_creates_once_and_records_primary(candidate):
    forge = Forge([pull(files=("other.py",))])
    result = create(forge)
    assert result["number"] == 99
    assert len(forge.writes) == 1
    assert "Bead: project-new" in forge.writes[0]["body"]
    assert "Overlap preflight:" in forge.writes[0]["body"]


def test_renamed_repository_refuses_before_any_post(candidate):
    forge = Forge()
    with pytest.raises(p.Refused, match="resolves to example/project"):
        p.run("unused", "example/previous", "main", "project-new", "body", "title", [],
              create=True, api=lambda path, body=None: (
                  {"id": 123, "full_name": REPO} if body is None else forge(path, body)))
    assert not forge.writes


@pytest.mark.parametrize("identity", [None, {}, [],
    {"id": True, "full_name": REPO}, {"id": 0, "full_name": REPO},
    {"id": 123, "full_name": "https://github.com/example/project"},
])
def test_unproven_repository_identity_refuses_before_post(candidate, identity):
    forge = Forge()
    def api(path, body=None):
        return identity if path == f"repos/{REPO}" else forge(path, body)
    with pytest.raises(p.Refused, match="identity unverified"):
        p.run("unused", REPO, "main", "project-new", "body", "title", [],
              create=True, api=api)
    assert not forge.writes


@pytest.mark.parametrize("changed", [
    {"id": 124, "full_name": REPO}, {"id": 123, "full_name": "example/renamed"},
])
def test_repository_identity_race_refuses_before_post(candidate, changed):
    forge = Forge()
    reads = 0
    def api(path, body=None):
        nonlocal reads
        if path == f"repos/{REPO}":
            reads += 1
            return {"id": 123, "full_name": REPO, "visibility": "private"} if reads == 1 else changed
        return forge(path, body)
    with pytest.raises(p.Refused):
        p.run("unused", REPO, "main", "project-new", "body", "title", [],
              create=True, api=api)
    assert reads == 2 and not forge.writes


def test_null_post_result_reports_unknown_on_stderr(candidate, monkeypatch, tmp_path, capsys):
    from shantytown.cli import build_parser
    forge = Forge()
    def api(path, body=None):
        if body is not None:
            forge.writes.append(body)
            return None
        return forge(path)
    monkeypatch.setattr(p, "github", api)
    body = tmp_path / "body.md"
    body.write_text("Concrete change")
    args = build_parser().parse_args([
        "repo", "pr", REPO, "--bead", "project-new", "--create",
        "--title", "Title", "--body-file", str(body),
    ])
    assert p.command(args) == 2
    output = capsys.readouterr()
    assert '"created": null' in output.out and "UNKNOWN" in output.err
    assert len(forge.writes) == 1


def test_overlap_independent_exact_head_and_reason_are_recorded(candidate):
    forge = Forge([pull()])
    d = {"number": 1, "head": OTHER, "action": "independent",
         "reason": "Different behavior in the shared module; integration covered."}
    assert create(forge, [d])["dispositions"] == [d]
    assert f"PR #1 @ {OTHER}: independent" in forge.writes[0]["body"]
    assert d["reason"] in forge.writes[0]["body"]


@pytest.mark.parametrize("decision", [None,
    {"number": 1, "head": HEAD, "action": "independent", "reason": "Reason long enough"},
    {"number": 1, "head": OTHER, "action": "independent", "reason": "short"},
    {"number": 1, "head": OTHER, "action": "absorb", "reason": "Copies and closes prior work"},
    {"number": 1, "head": OTHER, "action": "stack", "reason": "Stacks on existing work"},
])
def test_unresolved_or_invalid_overlap_creates_ready(candidate, decision):
    forge = Forge([pull()])
    result = create(forge, [decision] if decision else [])
    assert len(forge.writes) == 1 and forge.writes[0]['draft'] is False
    assert result['overlaps'][0]['number'] == 1
    assert 'Advisory: PR #1' in forge.writes[0]['body']


@pytest.mark.parametrize("change", [
    lambda f: f.rows[0]["head"].update(sha="d" * 40),
    lambda f: f.rows[0].update(body="Changed work-item binding"),
    lambda f: f.rows.append(pull(2)),
])
def test_inventory_race_is_advisory(candidate, change):
    forge = Forge([pull(files=("other.py",))]); forge.race = change
    result = create(forge)
    assert len(forge.writes) == 1
    assert result['created']


def test_incomplete_files_refuses_before_write(candidate):
    row = pull(); row["changed_files"] = 2
    forge = Forge([row])
    result = create(forge)
    assert len(forge.writes) == 1 and result['draft'] is False
    assert result['inventory_complete'] is False
    assert 'UNKNOWN' in forge.writes[0]['body']
    assert forge.comments == []


def test_renamed_old_path_is_an_overlap(candidate):
    row = pull(files=("src/renamed.py",)); row["file_rows"][0]["previous_filename"] = "src/shared.py"
    forge = Forge([row])
    result = create(forge)
    assert result['overlaps'][0]['files'] == ['src/shared.py']
    assert len(forge.writes) == 1 and forge.writes[0]['draft'] is False


def test_complete_pagination_and_bound():
    rows = list(range(101)); calls = []
    def api(path):
        calls.append(path); page = int(parse_qs(urlsplit(path).query)["page"][0])
        return rows[(page-1)*100:page*100]
    assert p.pages(api, "pulls?state=open") == rows
    assert len(calls) == 2
    with pytest.raises(p.Refused, match="coverage bound"):
        p.pages(lambda _: list(range(100)), "files", maximum=200)


def test_pr_head_changes_during_file_read():
    forge = Forge([pull()]); original = forge.__call__; details = 0
    def api(path):
        nonlocal details
        value = original(path)
        if path.endswith("pulls/1"):
            details += 1
            if details == 2:
                value["head"]["sha"] = HEAD
        return value
    with pytest.raises(p.Refused, match="changed"):
        p.inventory(api, REPO)


def test_dry_run_exercises_gates_but_never_posts(candidate):
    forge = Forge([pull()])
    preview = create(forge, dry_run=True)
    assert preview['would_create'] and preview['draft'] is False
    result = create(Forge(), dry_run=True)
    assert result["would_create"]
    assert "Bead: project-new" in result["body"]
    assert not forge.writes


def test_same_branch_already_open_refuses_even_disjoint(candidate):
    row = pull(files=("other.py",)); row["head"]["ref"] = "feature"
    forge = Forge([row])
    with pytest.raises(p.Refused, match="already has"):
        create(forge)
    assert not forge.writes


def test_lost_create_response_is_indeterminate_not_replayed(candidate):
    forge = Forge(); forge.lost_response = True
    with pytest.raises(p.Indeterminate, match="inspect remote"):
        create(forge)
    assert len(forge.writes) == 1


@pytest.mark.usefixtures("dead_forge_transport")
def test_candidate_real_git_and_unpushed_negative(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()
    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.org"); git("config", "user.name", "Test")
    (tmp_path / "file.py").write_text("base\n")
    git("add", "."); git("commit", "-qm", "base"); base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "feature"); (tmp_path / "file.py").write_text("change\n")
    git("commit", "-qam", "change"); head = git("rev-parse", "HEAD")
    git("remote", "add", "origin", "https://github.com/example/project.git")
    def api(path):
        return {"object": {"sha": head if path.endswith("feature") else base}}
    result = p.candidate(tmp_path, REPO, "main", api)
    assert result["files"] == ["file.py"] and result["head"] == head
    with pytest.raises(p.Refused, match="exact candidate"):
        p.candidate(tmp_path, REPO, "main", lambda _: {"sha": base})


def test_cli_surface_parses_create_and_dry_run():
    from shantytown.cli import build_parser
    args = build_parser().parse_args(["repo", "pr", REPO, "--bead", "project-new",
                                     "--create", "--dry-run"])
    assert args.create and args.dry_run and args.repository == REPO


def test_stack_positive_proves_base_and_ancestry(candidate, monkeypatch):
    candidate['base'] = OTHER
    ancestry = []
    monkeypatch.setattr(p, 'git', lambda checkout, *args: ancestry.append(args) or '')
    d = {'number': 1, 'head': OTHER, 'action': 'stack',
         'reason': 'Builds the follow-on behavior directly on this reviewed branch.'}
    result = create(Forge([pull()]), [d], dry_run=True)
    assert result['would_create']
    assert ancestry == [('merge-base', '--is-ancestor', OTHER, HEAD)]


def test_absorbed_closed_head_rechecked_before_create(candidate):
    row = pull(); row['state'] = 'closed'
    class ClosedForge(Forge):
        def __call__(self, path, body=None):
            if path.endswith('/pulls/1'):
                return deepcopy(row)
            return super().__call__(path, body)
    forge = ClosedForge()
    d = {'number': 1, 'head': OTHER, 'action': 'absorb',
         'reason': 'Superseded implementation is closed; copied behavior is tested.'}
    create(forge, [d])
    assert len(forge.writes) == 1
    assert 'absorb' in forge.writes[0]['body']


def test_command_real_dispatch_runs_gate_and_never_posts_without_create(candidate, monkeypatch, tmp_path, capsys):
    from shantytown.cli import main
    forge = Forge([pull()]); monkeypatch.setattr(p, 'github', forge)
    result = main(['--root', str(tmp_path), '--backend', 'files', 'repo', 'pr',
                   REPO, '--bead', 'project-new'])
    assert result == 0
    assert '"overlaps"' in capsys.readouterr().out
    assert not forge.writes


def test_missing_file_name_is_not_a_disjoint_result(candidate):
    row = pull(); row['file_rows'] = [{}]
    forge = Forge([row])
    result = create(forge)
    assert result['inventory_complete'] is False and result['draft'] is False
    assert 'UNKNOWN' in forge.writes[0]['body']


def test_candidate_race_during_recheck_refuses(candidate, monkeypatch):
    calls = 0
    def changing(*args):
        nonlocal calls
        calls += 1
        value = deepcopy(candidate)
        if calls > 1:
            value['head'] = 'd' * 40
        return value
    monkeypatch.setattr(p, 'candidate', changing)
    forge = Forge()
    with pytest.raises(p.Refused, match='changed'):
        create(forge)
    assert not forge.writes


def test_base_advancing_between_candidate_reads_reruns_once_and_creates(candidate, monkeypatch):
    """A PR landed on main between the two reads; head and branch are unchanged.
    That once refused the ending's PR with nothing left to rerun it."""
    reads = []
    def advancing(*args):
        value = deepcopy(candidate)
        if not reads:
            value['base'] = OTHER
        reads.append(value['base'])
        return value
    monkeypatch.setattr(p, 'candidate', advancing)
    forge = Forge()
    result = create(forge)
    assert result['number'] == 99 and len(forge.writes) == 1
    assert reads == [OTHER, BASE, BASE]


def test_base_advancing_again_on_the_rerun_refuses_with_both_reads(candidate, monkeypatch):
    bases = iter(["1" * 40, "2" * 40, "3" * 40, "4" * 40])
    def advancing(*args):
        return {**deepcopy(candidate), 'base': next(bases)}
    monkeypatch.setattr(p, 'candidate', advancing)
    forge = Forge()
    with pytest.raises(p.CandidateChanged) as raised:
        create(forge)
    assert not forge.writes and raised.value.create_sent is False
    assert [raised.value.candidates[k]['base'] for k in ('first', 'final')] == ["2" * 40, "3" * 40]


@pytest.mark.parametrize('field', ['head', 'head_ref'])
def test_head_or_branch_change_with_a_moved_base_still_refuses(candidate, monkeypatch, field):
    reads = []
    def changing(*args):
        value = deepcopy(candidate)
        if reads:
            value.update({field: 'd' * 40, 'base': OTHER})
        reads.append(value)
        return value
    monkeypatch.setattr(p, 'candidate', changing)
    forge = Forge()
    with pytest.raises(p.CandidateChanged) as raised:
        create(forge)
    assert not forge.writes and len(reads) == 2
    assert raised.value.candidates == {'first': reads[0], 'final': reads[1]}
    assert raised.value.create_sent is False


def test_refusal_after_the_create_request_is_not_marked_unsent(candidate):
    forge = Forge()
    forge.lost_response = True
    with pytest.raises(p.Indeterminate) as raised:
        create(forge)
    assert forge.writes and not hasattr(raised.value, 'create_sent')


@pytest.mark.parametrize('mutate', [
    lambda row: row['file_rows'][0].update(filename=''),
    lambda row: row['head'].update(sha=''),
    lambda row: row.update(changed_files=True),
    lambda row: row.update(file_rows=[{'filename': 'src/shared.py'}] * 2, changed_files=2),
])
def test_malformed_metadata_never_becomes_a_disjoint_pass(candidate, mutate):
    row = pull(); mutate(row); forge = Forge([row])
    result = create(forge)
    assert result['inventory_complete'] is False and result['draft'] is False
    assert len(forge.writes) == 1


@pytest.mark.parametrize('response', [
    {'head': 'malformed'},
    {'head': ['malformed'], 'base': {'sha': BASE}},
    {'head': {'sha': HEAD}, 'base': 'malformed'},
    {'head': {'sha': HEAD}, 'base': 42},
    {'head': {'sha': HEAD}, 'base': {'sha': BASE}, 'html_url': 'missing-number'},
    {'head': {'sha': HEAD}, 'base': {'sha': BASE}, 'number': True, 'html_url': 'wrong-number'},
    None,
    [],
])
def test_cli_malformed_post_response_is_indeterminate_once(candidate, monkeypatch, tmp_path, capsys, response):
    from shantytown.cli import main
    forge = Forge()
    def api(path, body=None):
        if body is not None:
            forge.writes.append(body)
            return deepcopy(response)
        return forge(path)
    monkeypatch.setattr(p, 'github', api)
    body = tmp_path / 'body.md'; body.write_text('Concrete change')
    rc = main(['--root', str(tmp_path), '--backend', 'files', 'repo', 'pr',
               REPO, '--bead', 'project-new', '--create', '--title', 'New work',
               '--body-file', str(body)])
    captured = capsys.readouterr()
    import json
    output = json.loads(captured.out)
    assert rc == 2 and output['outcome'] == 'indeterminate' and output['created'] is None
    assert 'Traceback' not in captured.err
    assert len(forge.writes) == 1


def test_read_existing_candidate_lists_other_overlaps(candidate):
    own = pull(99); own['head']['ref'] = 'feature'; own['head']['sha'] = HEAD
    forge = Forge([own, pull(1)])
    result = p.run('unused', REPO, 'main', 'project-new', '', '', [], api=forge)
    assert result['open_count'] == 2
    assert result['excluded_candidate_prs'] == [99]
    assert [p['number'] for p in result['overlaps']] == [1]
    assert not forge.writes


@pytest.mark.parametrize('login,ref', [
    ('release-plz[bot]', 'release-plz-2026'),
    ('release-please[bot]', 'release-please--main'),
    ('ledger-bot[bot]', 'ledger/daily'),
    ('github-actions[bot]', 'release-plz-2026'),
    ('github-actions[bot]', 'ledger/daily'),
])
def test_automation_excluded_without_reading_files(candidate, login, ref):
    row = pull(); row['user'] = {'login': login, 'type': 'Bot'}
    row['head']['ref'] = ref
    row['file_rows'] = [{}]  # Must never inspect this automation inventory.
    forge = Forge([row])
    result = create(forge)
    assert result['overlaps'] == [] and result['draft'] is False
    assert len(forge.writes) == 1


@pytest.mark.parametrize('user,ref', [
    ({'login': 'human', 'type': 'User'}, 'release-plz-2026'),
    ({'login': 'release-plz[bot]', 'type': 'User'}, 'release-plz-2026'),
    ({'login': 'github-actions[bot]', 'type': 'Bot'}, 'another-feature'),
    ({'login': 'unknown[bot]', 'type': 'Bot'}, 'ledger/daily'),
])
def test_title_branch_or_generic_bot_cannot_hide_overlap(candidate, user, ref):
    row = pull(); row['user'] = user; row['head']['ref'] = ref
    row['title'] = 'chore: release'
    forge = Forge([row]); result = create(forge)
    assert len(result['overlaps']) == 1 and forge.writes[0]['draft'] is False


def test_cli_create_overlap_no_disposition_is_success(candidate, monkeypatch, tmp_path, capsys):
    import json
    from shantytown.cli import main
    forge = Forge([pull()]); monkeypatch.setattr(p, 'github', forge)
    body = tmp_path / 'body.md'; body.write_text('Concrete change')
    rc = main(['--root', str(tmp_path), '--backend', 'files', 'repo', 'pr',
               REPO, '--bead', 'project-new', '--create', '--title', 'New work',
               '--body-file', str(body)])
    output = json.loads(capsys.readouterr().out)
    assert rc == 0 and output['created'] and len(forge.writes) == 1
    assert output['overlaps'][0]['head'] == OTHER
    assert output['overlaps'][0]['files'] == ['src/shared.py']
    assert output['warnings'][0] in forge.writes[0]['body']
    assert forge.comments == []
    assert forge.writes[0]['draft'] is False
    assert 'Advisory: PR #1' in forge.writes[0]['body']


def test_cli_ephemeral_creation_reports_missing_node(candidate, monkeypatch, tmp_path, capsys):
    import json
    from shantytown import publication_receipt
    from shantytown.cli import main

    forge = Forge()
    receipts = []
    monkeypatch.setattr(p, "github", forge)
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-example")
    monkeypatch.setattr(publication_receipt, "submit",
                        lambda root, name, receipt, checkout: receipts.append(receipt))
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\nverdict_graph = "urn:test:graph"\n')
    body = tmp_path / "body.md"
    body.write_text("Concrete change")
    rc = main(["--root", str(tmp_path), "--backend", "files", "repo", "pr", REPO,
               "--bead", "project-new", "--create", "--title", "New work", "--body-file", str(body)])
    output = capsys.readouterr()
    assert rc == 0 and len(forge.writes) == 1
    assert f"ERROR authorship NOT recorded for {REPO}#99: create result missing node_id" in output.err
    assert json.loads(output.out)["authorship"] == receipts[0]["authorship"] == (
        "NOT recorded: create result missing node_id")


def test_duplicate_appears_during_advice_still_prevents_second_post(candidate):
    forge = Forge()
    def race(f):
        row = pull(); row['head']['ref'] = 'feature'
        f.rows.append(row)
    forge.race = race
    with pytest.raises(p.Refused, match='already has'):
        create(forge)
    assert not forge.writes


def test_optional_unreadable_dispositions_do_not_block_creation(candidate, tmp_path):
    forge = Forge([pull()])
    result = p.run(
        'unused', REPO, 'main', 'project-new', 'Concrete change', 'Title',
        p.read_dispositions(tmp_path/'missing'), create=True, api=forge)
    assert result['created'] and forge.writes[0]['draft'] is False


@pytest.mark.parametrize('ref,title', [
    ('release-plz-2026-11-06T14-55-36Z', 'chore: release v0.18.0'),
    ('ledger/daily', 'chore(ledger): refresh evidence'),
])
def test_generated_automation_using_user_token_is_excluded(candidate, ref, title):
    row = pull(); row.update(user={'login': 'operator', 'type': 'User'}, title=title)
    row['head']['ref'] = ref; row['file_rows'] = [{}]
    forge = Forge([row]); result = create(forge)
    assert result['overlaps'] == [] and forge.writes[0]['draft'] is False


@pytest.mark.parametrize('ref,title', [
    ('release-plz-2026-11-06T14-55-36Z', 'Fix ordinary behavior'),
    ('human-feature', 'chore: release v0.18.0'),
    ('ledger/daily', 'Fix ordinary behavior'),
])
def test_generated_branch_or_title_alone_does_not_exclude(candidate, ref, title):
    row = pull(); row.update(user={'login': 'operator', 'type': 'User'}, title=title)
    row['head']['ref'] = ref
    forge = Forge([row]); result = create(forge)
    assert len(result['overlaps']) == 1 and forge.writes[0]['draft'] is False


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("label", [False, True])
def test_overlap_annotations(candidate, monkeypatch, public, label):
    from shantytown import publication_text
    forge = Forge([pull(bead="project-new")])
    annotations = []
    scans = []
    monkeypatch.setattr(publication_text, "commits", lambda *a, **kw: None)
    monkeypatch.setattr(publication_text, "scan", lambda texts, **kw: scans.extend(texts))
    def api(path, body=None):
        if path == f"repos/{REPO}" and public:
            return {"id": 123, "full_name": REPO, "visibility": "public"}
        if path.startswith(f"repos/{REPO}/labels?"):
            return [{"id": 7, "name": "overlap"}] if label else []
        if path.startswith(f"repos/{REPO}/issues/99/"):
            annotations.append((path, body))
            return {}
        return forge(path, body)
    result = create(api)
    assert result["draft"] is False and forge.writes[0]["draft"] is False
    body = forge.writes[0]["body"]
    assert body.count(f"PR #1 @ {OTHER}") == 1 and "src/shared.py" in body
    assert result["warnings"][0] in body and "dispositions" in body
    assert result["overlaps"] == [{"number": 1, "head": OTHER, "title": "Existing work",
                                   "draft": False, "files": ["src/shared.py"],
                                   "families": ["project-new"]}]
    if public:
        assert "project-new" not in body
        assert "families" not in body and result["inventory_digest"] not in body
        assert ("PR body", body) in scans
    else:
        assert "item families: project-new" in body
    assert annotations == ([(f"repos/{REPO}/issues/99/labels", {"labels": ["overlap"]})]
                           if label else [])
    if not label:
        assert any("label" in w and "absent" in w for w in result["warnings"])


@pytest.mark.parametrize("failed", ["read", "write"])
def test_annotation_failure_keeps_verified_create(candidate, failed):
    forge = Forge([pull()])
    def api(path, body=None):
        if "/labels" in path:
            if failed == "read" or body is not None:
                raise p.Refused("labels unavailable")
            return [{"id": 7, "name": "overlap"}]
        return forge(path, body)
    result = create(api)
    assert result["created"] and result["draft"] is False
    assert result["overlaps"][0]["head"] == OTHER
    assert any("labels unavailable" in w for w in result["warnings"])
    assert forge.comments == []


def test_explicit_draft_preserved(candidate):
    forge = Forge([pull()])
    assert create(forge, draft=True)["draft"] is True
    assert forge.writes[0]["draft"] is True


def test_unsafe_overlap_path_is_not_published(candidate, tmp_path, monkeypatch):
    root = tmp_path / ".shanty"
    root.mkdir()
    (root / "shantytown.toml").write_text(
        "[publication.denylist]\ninternal-host = 'node[.]example[.]test'\n")
    monkeypatch.setattr("shantytown.cli._default_root", lambda: root)
    candidate["files"] = ["config/node.example.test"]
    forge = Forge([pull(files=("config/node.example.test",))])
    result = create(forge, ending_public=True)
    assert result["created"] and result["draft"] is False
    assert forge.comments == []
    assert "node.example.test" not in forge.writes[0]["body"]
    assert result["overlaps"][0]["files"] == candidate["files"]
    assert any("Overlap details withheld" in w for w in result["warnings"])


@pytest.mark.parametrize('error_type', [p.GitHubError, p.ForgejoError])
def test_api_errors_use_neutral_text_without_losing_evidence(error_type):
    error = error_type('GET', 'repos/example/project', 1, 403, 'permission denied')
    assert str(error) == ('forge API failed: GET repos/example/project -> exit 1, '
                          'HTTP 403; stderr: permission denied; outcome unverified')
    assert error.detail()['http_status'] == 403


@pytest.mark.parametrize("forgejo", [False, True])
@pytest.mark.parametrize("status", [None, 404, 422, 403])
@pytest.mark.parametrize("failed_ref", ["topic/fix", "main"])
def test_candidate_branch_resolution(monkeypatch, tmp_path, forgejo, status, failed_ref):
    calls = []
    class FakeForgejo(p.ForgejoAPI):
        def __init__(self):
            pass
        def __call__(self, path):
            return request(path)
    def request(path):
        calls.append(path)
        endpoint = "branches" if forgejo else "git/ref/heads"
        assert path.startswith(f"repos/{REPO}/{endpoint}/")
        if path.endswith(("topic%2Ffix" if forgejo else "topic/fix") if failed_ref == "topic/fix" else "/main") and status:
            error = p.ForgejoError if forgejo else p.GitHubError
            raise error("GET", path, 1, status, "rejected")
        sha = HEAD if path.endswith("topic%2Ffix" if forgejo else "topic/fix") else BASE
        return {"commit": {"id": sha}} if forgejo else {"object": {"sha": sha}}
    monkeypatch.setattr(p, "verify_origin", lambda *a: None)
    monkeypatch.setattr(p, "require_clean_source", lambda *a: None)
    def git(checkout, *args):
        return {"symbolic-ref": "topic/fix", "rev-parse": HEAD,
                "diff": "file.py\0"}.get(args[0], "")
    monkeypatch.setattr(p, "git", git)
    api = FakeForgejo() if forgejo else request
    if status:
        absent = status == 404 or (not forgejo and status == 422)
        if absent:
            with pytest.raises(p.Refused, match=f"forge has no branch {failed_ref}"):
                p.candidate(tmp_path, REPO, "main", api)
        else:
            with pytest.raises(p.GitHubError) as error:
                p.candidate(tmp_path, REPO, "main", api)
            assert error.value.status == status
    else:
        result = p.candidate(tmp_path, REPO, "main", api)
        assert result["head"] == HEAD and result["base"] == BASE
        assert result["files"] == ["file.py"]
        assert calls[-1].endswith("/main")

@pytest.mark.parametrize('create_request', [True, False])
def test_missing_branch_is_pushed_before_creation_preflight(candidate, monkeypatch, create_request):
    calls = []
    def read_candidate(*args):
        calls.append('candidate')
        if calls.count('candidate') == 1:
            raise p.MissingBranch('feature')
        return deepcopy(candidate)
    monkeypatch.setattr(p, 'candidate', read_candidate)
    monkeypatch.setattr('shantytown.publication_text.check_push', lambda *a, **kw: calls.append('guard'))
    def git(checkout, *args):
        calls.append(args[0])
        return {'rev-parse': HEAD, 'symbolic-ref': 'feature',
                'remote': 'https://example.test/example/project.git',
                'ls-remote': f'{HEAD}\trefs/heads/feature'}.get(args[0], '')
    monkeypatch.setattr(p, 'git', git)
    forge = Forge()
    if create_request:
        result = create(forge)
        assert result['created']
        assert calls.index('guard') < calls.index('push') < calls.index('ls-remote')
        assert calls.index('ls-remote') < len(calls) - 1
    else:
        with pytest.raises(p.MissingBranch):
            p.run('.', REPO, 'main', 'project-new', '', '', [], api=forge)
        assert calls == ['candidate']

@pytest.mark.parametrize('remote', ['', f'{BASE}\trefs/heads/feature'])
def test_create_never_continues_after_mismatched_push_readback(candidate, monkeypatch, remote):
    monkeypatch.setattr(p, 'candidate', lambda *a: (_ for _ in ()).throw(p.MissingBranch('feature')))
    monkeypatch.setattr('shantytown.publication_text.check_push', lambda *a, **kw: None)
    monkeypatch.setattr(p, 'git', lambda tree, *args: {
        'symbolic-ref': 'feature', 'rev-parse': HEAD,
        'remote': 'https://example.test/example/project.git', 'ls-remote': remote,
    }.get(args[0], ''))
    forge = Forge()
    with pytest.raises(p.Refused, match='remote SHA unverified'):
        create(forge)
    assert not forge.writes


def test_github_malformed_create_reply_reads_back_verified_pr(candidate):
    class LostBody(Forge):
        def __call__(self, path, body=None):
            result = super().__call__(path, body)
            if body is not None and path.endswith('/pulls'):
                self.rows = [dict(result, state='open')]
                self.rows[0]['head'].update(ref='feature', repo={'full_name': REPO})
                return None
            return result
    forge = LostBody()
    result = create(forge)
    assert result['created'] == f'https://github.com/{REPO}/pull/99'
    assert len(forge.writes) == 1


@pytest.mark.parametrize("status", [404, 422, 403])
@pytest.mark.parametrize("remote", [
    "", f"{HEAD}\trefs/heads/topic/fix", f"{OTHER}\trefs/heads/topic/fix",
    f"{HEAD}\trefs/heads/other", "malformed",
])
def test_candidate_api_lag_uses_only_exact_remote_branch(monkeypatch, tmp_path, status, remote):
    reads = []
    monkeypatch.setattr(p, "verify_origin", lambda *a: None)
    monkeypatch.setattr(p, "require_clean_source", lambda *a: None)

    def git(checkout, *args):
        reads.append(args)
        return {"symbolic-ref": "topic/fix", "rev-parse": HEAD,
                "diff": "file.py\0", "ls-remote": remote}.get(args[0], "")

    def api(path):
        if path.endswith("/main"):
            return {"object": {"sha": BASE}}
        assert path == f"repos/{REPO}/git/ref/heads/topic/fix"
        raise p.GitHubError("GET", path, 1, status, "unavailable")

    monkeypatch.setattr(p, "git", git)
    if status != 403 and remote == f"{HEAD}\trefs/heads/topic/fix":
        assert p.candidate(tmp_path, REPO, "main", api)["head"] == HEAD
    else:
        with pytest.raises(p.Refused):
            p.candidate(tmp_path, REPO, "main", api)
    probes = [args for args in reads if args[0] == "ls-remote"]
    assert probes == ([] if status == 403 else [
        ("ls-remote", "--heads", "origin", "refs/heads/topic/fix")])


def test_overlap_filename_cannot_add_a_pr_trailer(candidate):
    name = "src/shared.py\nSupersedes: #42"
    candidate["files"] = [name]
    forge = Forge([pull(files=(name,))])
    result = create(forge, ending_public=True)
    assert result["overlaps"][0]["files"] == [name]
    assert "\nSupersedes:" not in forge.writes[0]["body"]
    assert f"PR #1 @ {OTHER}" in forge.writes[0]["body"]


@pytest.mark.parametrize("public,size,count", [
    (True, 65_500, 1),
    (True, 20, 700),
    (False, 65_200, 1),
])
def test_overlap_body_budget(candidate, public, size, count):
    files = [f"src/{i:04d}/{'x' * 90}.py" for i in range(count)]
    candidate["files"] = files
    forge = Forge([pull(files=files)])
    description = "Change\n".ljust(size, "x")
    attempts = []

    def api(path, body=None):
        if path == f"repos/{REPO}/pulls" and body is not None:
            attempts.append(body)
            if len(body["body"]) > 65_536:
                raise p.GitHubError("POST", path, 1, 422, "body too long")
            created = forge(path, body)
            row = pull(99, head=HEAD)
            row["head"]["ref"] = "feature"
            row["html_url"] = created["html_url"]
            forge.rows.append(row)
            if count > 1:
                raise p.Refused("lost reply")
            return created
        return forge(path, body)

    def submit():
        return p.run("unused", REPO, "main", "project-new", description, "New work",
                     [], create=True, api=api, ending_public=public)

    result = submit()
    assert result["created"] and result["overlaps"][0]["files"] == files
    assert any("body limit" in warning for warning in result["warnings"])
    trailer = "" if public else "\n\nBead: project-new\n\nOverlap preflight: " + result["inventory_digest"]
    assert forge.writes[0]["body"] == description + trailer
    with pytest.raises(p.Refused, match="already has an open PR"):
        submit()
    assert len(attempts) == len(forge.writes) == 1
    assert forge.comments == []


def test_publication_checks_complete_creation_text(candidate, publication_tool):
    forge = Forge()
    create(forge)
    request, = publication_tool
    assert request["repository_id"] == 123 and request["repository"] == REPO
    assert request["operation"] == "pull.create" and HEAD in request["target"]
    assert "Overlap preflight:" in request["body"]
    assert forge.writes[0]["body"] == request["body"].rstrip() + (
        "\n\n-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent `writer`")


def test_refusal_precedes_create_attempt(candidate, publication_tool, monkeypatch):
    from shantytown import actor_identity
    monkeypatch.setattr(actor_identity, "authenticated_actor", lambda: None)
    forge = Forge()
    with pytest.raises(p.Refused, match="operator") as error:
        create(forge)
    assert error.value.create_sent is False and not forge.writes and not publication_tool


def test_job_creation_ignores_controller_and_rejects_changed_binding(
        candidate, publication_tool, tmp_path, monkeypatch):
    from shantytown import ephemeral as eph
    monkeypatch.setenv("SHANTY_AGENT", "controller")
    job = dict(name="eph-task-abc123", job="task", forge="github", repo=REPO,
               item="project-new", state=eph.LIVE, spawned_at=1)
    eph.write(tmp_path, job)
    forge = Forge()
    create(forge, job=(tmp_path, job))
    assert forge.writes[0]["body"].endswith("`eph-task-abc123`")
    eph.write(tmp_path, dict(job, spawned_at=2))
    with pytest.raises(p.Refused, match="operator"):
        create(forge, job=(tmp_path, job))
    assert len(publication_tool) == len(forge.writes) == 1
