from unittest.mock import Mock

import pytest

from shantytown.github_publication import (
    BoundJob, Decision, Publication, Refused, Session, checked_publication,
)


FOOTER = "-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent `writer`"


def check(policies, **changes):
    fields = dict(repo="Example/new", resolved={"full_name": "Example/new", "id": 42},
                  author="writer", evidence=Session("writer"), body="private")
    return checked_publication(policies=policies, **(fields | changes))


@pytest.mark.parametrize("evidence", [Session("writer"), BoundJob("writer")])
def test_passes_exact_final_payload_each_time(evidence, monkeypatch):
    monkeypatch.setenv("SHANTY_AGENT", "controller")
    body = "hold-v1 reason\n\n<!-- marker -->\n\n" + FOOTER
    expected = Publication(("Example", "new"), body, "writer")
    policies = Mock()
    policies.check.side_effect = [Decision.ALLOW, Decision.OPERATOR_CONSENT]
    result = check(policies, evidence=evidence, body=body)
    policies.check.assert_called_once_with(expected, evidence)
    assert result is policies.check.call_args.args[0]
    assert body not in repr(result)
    with pytest.raises(Refused, match="operator"):
        check(policies, evidence=evidence, body=result.body)
    assert policies.check.call_count == 2


@pytest.mark.parametrize("changes", [
    dict(resolved=None), dict(resolved={"id": True, "full_name": "Example/new"}),
    dict(resolved={"id": 1, "full_name": "other/new"}), dict(author=None),
    dict(evidence=None), dict(evidence="writer"), dict(evidence=BoundJob("controller")),
    dict(author="a\n", evidence=Session("a\n")), dict(author="`spoof`", evidence=Session("`spoof`")),
    dict(author="-bad", evidence=BoundJob("-bad")), dict(body=None),
])
def test_unbound_input_never_reaches_policy(changes):
    policies = Mock()
    with pytest.raises(Refused):
        check(policies, **changes)
    policies.check.assert_not_called()


@pytest.mark.parametrize("repo", ["", "a/..", "a/b/c", "github.com/a/b", "a/b?c", "а/b"])
def test_ambiguous_target(repo):
    with pytest.raises(Refused, match="repository"):
        check(None, repo=repo, resolved={"id": 42, "full_name": repo})


@pytest.mark.parametrize("decision", [None, False, True, 1, "Allow", {"allowed": True}])
def test_only_explicit_allow(decision):
    policies = Mock()
    policies.check.return_value = decision
    with pytest.raises(Refused, match="operator"):
        check(policies)


@pytest.mark.parametrize("owner,body,decision", [
    ("Example", "missing", Decision.ATTRIBUTION),
    ("Example", FOOTER + "\n\n" + FOOTER, Decision.ATTRIBUTION),
    ("Example-extra", FOOTER, Decision.EXTERNAL_ATTRIBUTION),
    ("other", "no proof", Decision.OPERATOR_CONSENT),
    ("Example", FOOTER, Decision.DESTINATION),
    ("Example", FOOTER, Decision.IDENTITY),
])
def test_policy_refusals_are_final(owner, body, decision):
    policies = Mock()
    policies.check.return_value = decision
    repo = owner + "/new"
    with pytest.raises(Refused, match="operator"):
        check(policies, repo=repo, resolved={"id": 42, "full_name": repo}, body=body)
    policies.check.assert_called_once_with(Publication((owner, "new"), body, "writer"), Session("writer"))


def test_failure_does_not_disclose_text():
    policies = Mock()
    policies.check.side_effect = TimeoutError("private")
    with pytest.raises(Refused, match="operator") as error:
        check(policies)
    assert "private" not in str(error.value)
    assert error.value.__context__ is None
