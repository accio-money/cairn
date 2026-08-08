"""Tests for cairn.github -- the parsing rules that decide what counts as
"unresolved", plus the failure modes that must raise rather than quietly
report "no PR". `gh` is a fake runner injected at every call site; nothing here
shells out or touches the network.
"""

from __future__ import annotations

import subprocess

import pytest

from cairn import github


def _completed(stdout, returncode=0, stderr=""):
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


class FakeGh:
    """Replays canned responses: `gh repo view` first, then `gh api graphql`."""

    def __init__(self, graphql_payload, repo_payload='{"owner": {"login": "acme"}, "name": "widget"}'):
        self.graphql_payload = graphql_payload
        self.repo_payload = repo_payload
        self.calls: list[list[str]] = []

    def __call__(self, args, cwd, timeout_s):
        self.calls.append(list(args))
        if args[:2] == ["repo", "view"]:
            return _completed(self.repo_payload)
        return _completed(self.graphql_payload)


def _graphql(pr_nodes: str) -> str:
    return '{"data": {"repository": {"pullRequests": {"nodes": [%s]}}}}' % pr_nodes


def _pr_node(threads: str = "", reviews: str = "") -> str:
    return """
    {
      "number": 7, "url": "https://github.com/acme/widget/pull/7", "headRefOid": "abc123",
      "reviewThreads": {"nodes": [%s]},
      "reviews": {"nodes": [%s]}
    }
    """ % (threads, reviews)


# -- "no PR" is the only thing None may mean -----------------------------------


def test_no_open_pr_for_branch_returns_none():
    fake = FakeGh(_graphql(""))
    assert github.pr_for_branch("/wt", "cairn/eng-1", runner=fake) is None


@pytest.mark.parametrize(
    "fake,match",
    [
        (FakeGh("not json at all"), "unparseable"),
        (FakeGh('{"errors": [{"message": "bad credentials"}]}'), "bad credentials"),
        (FakeGh('{"data": {"repository": null}}'), "unexpected"),
    ],
)
def test_failures_raise_rather_than_looking_like_no_pr(fake, match):
    """The expensive wrong answer: reporting "no PR" on an auth or network
    failure tells build() this is new work, and it rewrites over a human's
    review feedback."""
    with pytest.raises(github.GitHubError, match=match):
        github.pr_for_branch("/wt", "cairn/eng-1", runner=fake)


def test_nonzero_gh_exit_raises_with_stderr():
    def failing(args, cwd, timeout_s):
        return _completed("", returncode=1, stderr="gh: not authenticated")

    with pytest.raises(github.GitHubError, match="not authenticated"):
        github.pr_for_branch("/wt", "cairn/eng-1", runner=failing)


# -- review threads ------------------------------------------------------------


_RESOLVED = """
{"isResolved": true, "isOutdated": false, "path": "a.py", "line": 1,
 "comments": {"nodes": [{"author": {"login": "alice"}, "body": "already handled"}]}}
"""
_UNRESOLVED = """
{"isResolved": false, "isOutdated": false, "path": "src/io.py", "line": 88,
 "comments": {"nodes": [{"author": {"login": "alice"}, "body": "leaks a handle"}]}}
"""
_UNRESOLVED_WITH_REPLY = """
{"isResolved": false, "isOutdated": true, "path": "src/io.py", "line": 88,
 "comments": {"nodes": [{"author": {"login": "alice"}, "body": "leaks a handle"},
                        {"author": {"login": "alice"}, "body": "actually use a context manager"}]}}
"""


def test_resolved_threads_are_dropped_and_unresolved_kept():
    fake = FakeGh(_graphql(_pr_node(threads=f"{_RESOLVED}, {_UNRESOLVED}")))
    pr = github.pr_for_branch("/wt", "cairn/eng-1", runner=fake)

    assert pr is not None
    assert pr.number == 7
    assert pr.head_sha == "abc123"
    assert [f.body for f in pr.feedback] == ["@alice: leaks a handle"]
    assert pr.feedback[0].path == "src/io.py"
    assert pr.feedback[0].line == 88


def test_thread_replies_are_included_because_that_is_where_the_ask_gets_refined():
    fake = FakeGh(_graphql(_pr_node(threads=_UNRESOLVED_WITH_REPLY)))
    pr = github.pr_for_branch("/wt", "cairn/eng-1", runner=fake)

    assert "context manager" in pr.feedback[0].body
    assert pr.feedback[0].outdated is True


# -- CHANGES_REQUESTED reviews -------------------------------------------------


def test_changes_requested_is_reported():
    reviews = """
    {"author": {"login": "bob"}, "state": "CHANGES_REQUESTED", "body": "split this up",
     "submittedAt": "2026-08-01T00:00:00Z"}
    """
    fake = FakeGh(_graphql(_pr_node(reviews=reviews)))
    pr = github.pr_for_branch("/wt", "cairn/eng-1", runner=fake)

    assert [(f.kind, f.author, f.body) for f in pr.feedback] == [
        ("changes_requested", "bob", "split this up")
    ]


def test_a_later_approval_from_the_same_author_supersedes_their_changes_request():
    reviews = """
    {"author": {"login": "bob"}, "state": "CHANGES_REQUESTED", "body": "split this up",
     "submittedAt": "2026-08-01T00:00:00Z"},
    {"author": {"login": "bob"}, "state": "APPROVED", "body": "better",
     "submittedAt": "2026-08-02T00:00:00Z"}
    """
    fake = FakeGh(_graphql(_pr_node(reviews=reviews)))
    pr = github.pr_for_branch("/wt", "cairn/eng-1", runner=fake)

    assert pr.feedback == ()


def test_another_authors_approval_does_not_supersede_a_changes_request():
    reviews = """
    {"author": {"login": "bob"}, "state": "CHANGES_REQUESTED", "body": "split this up",
     "submittedAt": "2026-08-01T00:00:00Z"},
    {"author": {"login": "carol"}, "state": "APPROVED", "body": "lgtm",
     "submittedAt": "2026-08-02T00:00:00Z"}
    """
    fake = FakeGh(_graphql(_pr_node(reviews=reviews)))
    pr = github.pr_for_branch("/wt", "cairn/eng-1", runner=fake)

    assert [f.author for f in pr.feedback] == ["bob"]


def test_commented_reviews_carry_no_verdict_and_are_ignored():
    reviews = """
    {"author": {"login": "bob"}, "state": "COMMENTED", "body": "just thinking out loud",
     "submittedAt": "2026-08-01T00:00:00Z"}
    """
    fake = FakeGh(_graphql(_pr_node(reviews=reviews)))
    assert github.pr_for_branch("/wt", "cairn/eng-1", runner=fake).feedback == ()


# -- the hash reconcile.py's build guard depends on ----------------------------


def test_feedback_hash_ignores_ordering():
    a = github.Feedback(kind="thread", author="alice", body="x", path="a.py", line=1)
    b = github.Feedback(kind="changes_requested", author="bob", body="y")
    assert github.feedback_hash((a, b)) == github.feedback_hash((b, a))


def test_feedback_hash_changes_when_a_comment_is_added():
    a = github.Feedback(kind="thread", author="alice", body="x", path="a.py", line=1)
    b = github.Feedback(kind="thread", author="bob", body="y", path="a.py", line=2)
    assert github.feedback_hash((a,)) != github.feedback_hash((a, b))


def test_feedback_hash_of_nothing_is_stable():
    assert github.feedback_hash(()) == github.feedback_hash(())
