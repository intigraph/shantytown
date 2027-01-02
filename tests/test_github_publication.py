from unittest.mock import Mock

import pytest

from shantytown.github_publication import Publication, Refused, checked_publication


FOOTER = "-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent `writer`"


def check(evaluate, **changes):
    fields = dict(repo="ExAmPlE/new", resolved={"full_name": "ExAmPlE/new", "id": 42},
                  operation="comment.create", target="issues/7", author="writer",
                  bound_name="writer", body="private")
    return checked_publication(evaluate=evaluate, **(fields | changes))


@pytest.mark.parametrize("operation", [
    "pull.create", "pull.edit", "issue.create", "issue.edit", "comment.create",
    "comment.edit", "review.create", "reply.create",
])
def test_passes_exact_final_payload_each_time(operation):
    body = "hold-v1 reason\n\n<!-- marker -->\n\n" + FOOTER
    expected = Publication(42, "ExAmPlE/new", operation, "issues/7", "writer", body)
    policy = Mock(side_effect=[True, False])
    result = check(policy, operation=operation, body=body)
    policy.assert_called_once_with(expected)
    assert result is policy.call_args.args[0]
    assert body not in repr(result)
    with pytest.raises(Refused, match="operator"):
        check(policy, operation=operation, body=result.body)
    assert policy.call_count == 2


@pytest.mark.parametrize("changes", [
    dict(resolved=None), dict(resolved={"id": True, "full_name": "ExAmPlE/new"}),
    dict(resolved={"id": 1, "full_name": "other/new"}), dict(author=None),
    dict(bound_name=""), dict(bound_name="controller"), dict(author="a\n", bound_name="a\n"),
    dict(author="`spoof`", bound_name="`spoof`"), dict(operation=""), dict(target=" "),
    dict(body=None),
])
def test_unbound_input_never_reaches_policy(changes):
    policy = Mock(return_value=True)
    with pytest.raises(Refused):
        check(policy, **changes)
    policy.assert_not_called()


@pytest.mark.parametrize("repo", ["", "a/..", "a/b/c", "github.com/a/b", "a/b?c", "а/b"])
def test_ambiguous_target(repo):
    with pytest.raises(Refused, match="repository"):
        check(lambda _: True, repo=repo, resolved={"id": 42, "full_name": repo})


@pytest.mark.parametrize("decision", [None, False, 1, "allow", {"allowed": True}])
def test_only_explicit_allow(decision):
    with pytest.raises(Refused, match="operator"):
        check(lambda _: decision)


@pytest.mark.parametrize("repo,body", [
    ("example/another", "missing"), ("example/new", FOOTER + "\n\n" + FOOTER),
    ("example-extra/new", "outside"), ("other/new", "no proof"),
])
def test_policy_refusals_are_final(repo, body):
    policy = Mock(return_value=False)
    with pytest.raises(Refused, match="operator"):
        check(policy, repo=repo, resolved={"id": 42, "full_name": repo}, body=body)
    policy.assert_called_once_with(Publication(42, repo, "comment.create", "issues/7", "writer", body))


def test_failure_does_not_disclose_text():
    with pytest.raises(Refused, match="operator") as error:
        check(Mock(side_effect=TimeoutError("private")))
    assert "private" not in str(error.value)
    assert error.value.__context__ is None


def test_uninstalled_skips_even_identity_and_network():
    from shantytown import github_publication as publication
    assert publication.comment(None, "outside/project", 7, "plain") == "plain"


@pytest.mark.parametrize("code,output", [
    (1, b"private"), (0, b"invalid"), (0, b'{"body": true}'),
    (0, b'{"body":"unsigned"}'), (0, b'{"body":"x","body":"y"}'),
    (0, b'{"body":"x","permit":true}'), (0, b"x" * 524289),
])
def test_external_or_invalid_reply_never_publishes(monkeypatch, publication_tool, code, output):
    from shantytown import github_publication as publication
    run = Mock(return_value=Mock(returncode=code, stdout=output))
    monkeypatch.setattr(publication.subprocess, "run", run)
    with pytest.raises(Refused, match="operator") as exc:
        publication.comment(lambda path: dict(id=1, full_name="outside/project"),
                            "outside/project", 1, "private")
    assert "private" not in str(exc.value) and exc.value.__context__ is None
    assert run.call_count == 1 and "private" not in str(run.call_args.args)


@pytest.mark.parametrize("invalid", ["mismatch", "timeout", "oversize", "redirect", "malformed"])
def test_refused_comment_leaves_marker_unwritten(invalid, publication_tool, monkeypatch):
    from shantytown import github_publication as publication, pr_binding
    forge = pr_binding.GitHubAdapter()
    identity = {"full_name": "Example/Project", "id": 7}
    forge.api = Mock(return_value=identity)
    text = "private"
    if invalid == "mismatch":
        monkeypatch.setenv("SHANTY_AGENT", "someone-else")
    elif invalid == "timeout":
        monkeypatch.setattr(publication.subprocess, "run", Mock(side_effect=TimeoutError(text)))
    elif invalid == "oversize":
        text *= 80000
    elif invalid == "redirect":
        identity["full_name"] = "external/project"
    else:
        identity["id"] = False
    with pytest.raises(pr_binding.Refused, match="operator"):
        forge.comment("example/project", 7, text)
    assert all(call.args == ("repos/example/project",) for call in forge.api.call_args_list)
    assert not publication_tool


def test_lifecycle_marker_uses_resolved_repository(publication_tool):
    from shantytown import pr_binding
    forge = pr_binding.GitHubAdapter()
    forge.api = Mock(return_value={"full_name": "Example/Project", "id": 7})
    text = "closed\n\n<!-- marker -->"
    forge.comment("example/project", 7, text)
    assert publication_tool[0]["repository"] == "Example/Project"
    forge.api.assert_called_with("repos/example/project/issues/7/comments", {"body": text + "\n\n" + FOOTER})


def test_combined_install_detected_without_a_switch(monkeypatch):
    from shantytown import github_publication as publication
    monkeypatch.setattr(publication.shutil, "which", lambda name: "/tools/" + name)
    assert publication.installed() == "/tools/yupana"


def test_command_cannot_change_prose_or_author(monkeypatch, publication_tool):
    import json
    from shantytown import github_publication as publication
    for forged in ("changed\n\n" + FOOTER, "private\n\n" + FOOTER.replace("writer", "other")):
        reply = Mock(returncode=0, stdout=json.dumps({"body": forged}).encode())
        monkeypatch.setattr(publication.subprocess, "run", Mock(return_value=reply))
        with pytest.raises(Refused):
            publication.comment(lambda path: dict(id=1, full_name="example/project"),
                                "example/project", 1, "private")


@pytest.mark.parametrize("ending", ["  ", "\t", "  \r\n", "  \n\n"])
@pytest.mark.parametrize("operation,number,target", [
    ("issue.create", None, "issues"), ("issue.edit", 9, "issues/9"),
    ("comment.create", 9, "issues/9"),
])
def test_markdown_and_exact_retry(publication_tool, ending, operation, number, target):
    from shantytown import github_publication as publication
    api = Mock(return_value={"id": 1, "full_name": "example/project"})
    original = "line" + ending
    expected = original.rstrip("\r\n") + "\n\n" + FOOTER
    for text in (original, expected):
        assert publication.approved(api, "example/project", operation, target, text,
                                    number=number) == expected
    assert [request["body"] for request in publication_tool] == [original, expected]


@pytest.mark.parametrize("text", ["line", "line ", "line   ", "line  \nextra"])
def test_changed_markdown_refused(monkeypatch, publication_tool, text):
    import json
    from shantytown import github_publication as publication
    reply = Mock(returncode=0, stdout=json.dumps({"body": text + "\n\n" + FOOTER}).encode())
    monkeypatch.setattr(publication.subprocess, "run", Mock(return_value=reply))
    with pytest.raises(Refused):
        publication.comment(Mock(return_value=dict(id=1, full_name="example/project")),
                            "example/project", 1, "line  ")


@pytest.mark.parametrize("operation,number,target", [
    ("issue.create", 7, "issues"), ("issue.create", None, "issues/7"),
    ("issue.edit", None, "issues"), ("issue.edit", 7, "issues/8"),
])
def test_issue_target_must_match_operation(publication_tool, operation, number, target):
    from shantytown import github_publication as publication
    with pytest.raises(Refused):
        publication.approved(Mock(return_value=dict(id=1, full_name="example/project")),
                             "example/project", operation, target, "line", number=number)
    assert not publication_tool


@pytest.mark.parametrize("skill,variable,args", [
    ("dispatch-work/dispatch", "DISPATCH_GH_REPO", ("Title",)),
    ("session-retro/file_improvement", "RETRO_GH_REPO", ("Title", "Markdown  ")),
])
@pytest.mark.parametrize("default", [False, True])
def test_skill_issue_creation(monkeypatch, publication_tool, skill, variable, args, default):
    import runpy
    from pathlib import Path
    from shantytown import github_publication as publication, pr_binding

    script = Path(__file__).parents[1] / "skills" / (skill + ".py")
    create = runpy.run_path(str(script))["create_gh"]
    monkeypatch.setattr(create.__globals__["shutil"], "which", lambda _: "/tools/yupana")
    monkeypatch.setitem(create.__globals__, "_run", Mock(side_effect=AssertionError("raw gh")))
    repo = "example/project"
    if default:
        monkeypatch.delenv(variable, raising=False)
        policy = publication.subprocess.run
        def run(argv, **kwargs):
            if argv == ["gh", "repo", "view", "--json", "url"]:
                return Mock(stdout=b'{"url":"https://github.com/example/project"}')
            return policy(argv, **kwargs)
        monkeypatch.setattr(publication.subprocess, "run", run)
    else:
        monkeypatch.setenv(variable, repo)
    resolved = dict(id=7, full_name=repo)
    api = Mock(side_effect=[resolved, {"number": 12}, dict(id=7, full_name="other/project")])
    monkeypatch.setattr(pr_binding.GitHubAdapter, "api", api)
    assert create(*args) == "#12"
    request, = publication_tool
    assert request["operation"] == "issue.create" and request["target"] == "issues"
    assert request["body"] == args[-1]
    api.assert_called_with("repos/example/project/issues",
                           {"title": "Title", "body": args[-1] + "\n\n" + FOOTER})
    with pytest.raises(RuntimeError, match="operator"):
        create(*args)
    assert api.call_count == 3 and len(publication_tool) == 1


@pytest.mark.parametrize("name", ["-flag", "_agent", "a" * 129])
def test_unsafe_identity_refused_even_when_matching(name):
    with pytest.raises(Refused):
        check(lambda _: True, author=name, bound_name=name)


def test_queued_author_independent_of_controller(tmp_path, monkeypatch, publication_tool):
    from shantytown import github_publication as publication, ephemeral as eph
    monkeypatch.setenv("SHANTY_AGENT", "controller")
    rec = dict(name="eph-task-abc123", job="task", forge="github", repo="example/project", pr=7)
    eph.write(tmp_path, rec)
    api = Mock(return_value=dict(id=7, full_name=rec["repo"]))
    with pytest.raises(Refused):
        publication.comment(api, rec["repo"], 7, "line", job=(tmp_path, rec), claimed="controller")
    eph._write_record(tmp_path, eph._path(tmp_path, rec["name"]), dict(rec, name="eph-task-xyz123"))
    with pytest.raises(Refused):
        publication.comment(api, rec["repo"], 7, "line", job=(tmp_path, rec))
    assert not publication_tool


@pytest.mark.parametrize("separator", ["", "\n", "\n\n\n"])
def test_invalid_footer_separator_refused(monkeypatch, publication_tool, separator):
    import json
    from shantytown import github_publication as publication
    output = json.dumps({"body": "line  " + separator + FOOTER}).encode()
    monkeypatch.setattr(publication.subprocess, "run", Mock(return_value=Mock(returncode=0, stdout=output)))
    with pytest.raises(Refused):
        publication.comment(Mock(return_value=dict(id=1, full_name="example/project")),
                            "example/project", 1, "line  ")


@pytest.mark.parametrize("code,said", [(2, "github-publication"), (1, "operator")])
def test_refusal_tells_an_old_yupana_from_a_refused_text(monkeypatch, publication_tool, code, said):
    from shantytown import github_publication as publication
    monkeypatch.setattr(publication.subprocess, "run",
                        Mock(return_value=Mock(returncode=code, stdout=b"private")))
    with pytest.raises(Refused, match=said) as exc:
        publication.comment(lambda path: dict(id=1, full_name="example/project"),
                            "example/project", 1, "private")
    assert ("too old" in str(exc.value)) == (code == 2)
    assert "private" not in str(exc.value) and exc.value.__context__ is None


def test_missing_policy_is_named_and_a_claimed_name_is_not_proof(monkeypatch, publication_tool):
    from shantytown import actor_identity, github_publication as publication
    monkeypatch.setattr(actor_identity, "authenticated_actor", lambda: None)
    monkeypatch.setenv("SHANTY_AGENT", "writer")
    for claimed in (None, "writer"):
        with pytest.raises(Refused, match="identity policy"):
            publication.comment(lambda path: pytest.fail("no read"), "example/project", 1, "text",
                                claimed=claimed)
    assert not publication_tool
