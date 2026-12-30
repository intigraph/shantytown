from unittest.mock import Mock

import pytest

from shantytown.github_publication import Publication, Refused, checked_publication


FOOTER = "-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent `writer`"


def check(evaluate, **changes):
    fields = dict(repo="InTiGrApH/new", resolved={"full_name": "InTiGrApH/new", "id": 42},
                  operation="comment.create", target="issues/7", author="writer",
                  bound_name="writer", body="private")
    return checked_publication(evaluate=evaluate, **(fields | changes))


@pytest.mark.parametrize("operation", [
    "pull.create", "pull.edit", "issue.create", "issue.edit", "comment.create",
    "comment.edit", "review.create", "reply.create",
])
def test_passes_exact_final_payload_each_time(operation):
    body = "hold-v1 reason\n\n<!-- marker -->\n\n" + FOOTER
    expected = Publication(42, "InTiGrApH/new", operation, "issues/7", "writer", body)
    policy = Mock(side_effect=[True, False])
    result = check(policy, operation=operation, body=body)
    policy.assert_called_once_with(expected)
    assert result is policy.call_args.args[0]
    assert body not in repr(result)
    with pytest.raises(Refused, match="operator"):
        check(policy, operation=operation, body=result.body)
    assert policy.call_count == 2


@pytest.mark.parametrize("changes", [
    dict(resolved=None), dict(resolved={"id": True, "full_name": "InTiGrApH/new"}),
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
    ("scbrown/another", "missing"), ("intigraph/new", FOOTER + "\n\n" + FOOTER),
    ("intigraph-extra/new", "outside"), ("other/new", "no proof"),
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
