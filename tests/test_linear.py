"""Tests for cairn.linear. Transport is always mocked -- no network calls."""

from __future__ import annotations

import json

import httpx
import pytest

from cairn import linear


class RecordingTransport(httpx.BaseTransport):
    """Records every request it sees and answers from a canned-response queue,
    keyed off the GraphQL operation name embedded in the query text."""

    def __init__(self, responder):
        self.requests: list[httpx.Request] = []
        self._responder = responder

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._responder(request, len(self.requests))

    def sent_queries(self) -> list[str]:
        return [json.loads(r.content)["query"] for r in self.requests]

    def sent_variables(self) -> list[dict]:
        return [json.loads(r.content)["variables"] for r in self.requests]


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


def make_client(responder, sleep=None) -> tuple[linear.LinearClient, RecordingTransport]:
    transport = RecordingTransport(responder)
    http_client = httpx.Client(transport=transport)
    sleeps = []

    def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client = linear.LinearClient(
        api_key="test-key",
        client=http_client,
        sleep=sleep or _record_sleep,
    )
    client._recorded_sleeps = sleeps  # test-only hook
    return client, transport


def _issue_node(identifier: str, **overrides) -> dict:
    node = {
        "id": f"uuid-{identifier}",
        "identifier": identifier,
        "title": f"Title for {identifier}",
        "description": None,
        "url": f"https://linear.app/team/issue/{identifier}",
        "branchName": identifier.lower(),
        "state": {"name": "In Progress", "type": "started"},
        "assignee": {"name": "Ada Lovelace"},
        "labels": {"nodes": [{"id": "lbl-1", "name": "bug"}]},
    }
    node.update(overrides)
    return node


# -- get_issue --------------------------------------------------------------


def test_get_issue_maps_all_required_fields():
    def responder(request, n):
        return _ok({"issue": _issue_node("ENG-142", description="body text")})

    client, transport = make_client(responder)
    issue = client.get_issue("ENG-142")

    assert issue.id == "uuid-ENG-142"
    assert issue.identifier == "ENG-142"
    assert issue.title == "Title for ENG-142"
    assert issue.description == "body text"
    assert issue.state_name == "In Progress"
    assert issue.assignee_name == "Ada Lovelace"
    assert issue.labels == ("bug",)
    assert issue.branch_name == "eng-142"
    assert issue.url == "https://linear.app/team/issue/ENG-142"
    assert "query GetIssue" in transport.sent_queries()[0]


def test_get_issue_unassigned_maps_to_none():
    def responder(request, n):
        return _ok({"issue": _issue_node("ENG-1", assignee=None)})

    client, _ = make_client(responder)
    issue = client.get_issue("ENG-1")
    assert issue.assignee_name is None


# -- get_blockers: the direction-sensitive test ------------------------------


def test_get_blockers_returns_source_not_target_and_filters_by_type():
    """Regression guard for the exact bug the task warns about.

    Fixture deliberately gives the "issue" (source/blocker) and "relatedIssue"
    (target/the queried issue itself) sub-objects DIFFERENT identifiers. A
    reversed implementation -- one that reads `.relatedIssue` instead of
    `.issue`, or that queries `Issue.relations` instead of
    `Issue.inverseRelations` -- would return ENG-QUERIED (itself) instead of
    ENG-BLOCKER, or would silently return issues *this* issue blocks instead
    of issues blocking it. Both are asserted against directly.
    """

    def responder(request, n):
        body = json.loads(request.content)
        assert "inverseRelations(" in body["query"], (
            "must query Issue.inverseRelations (incoming relations), not "
            "Issue.relations (outgoing) -- see module docstring on direction"
        )
        return _ok(
            {
                "issue": {
                    "inverseRelations": {
                        "nodes": [
                            {
                                "type": "blocks",
                                "issue": _issue_node("ENG-BLOCKER"),
                                # Present so a wrongly-reversed implementation
                                # that reads relatedIssue would visibly return
                                # the wrong issue instead of erroring.
                                "relatedIssue": _issue_node("ENG-QUERIED"),
                            },
                            {
                                "type": "related",
                                "issue": _issue_node("ENG-NOT-A-BLOCKER"),
                                "relatedIssue": _issue_node("ENG-QUERIED"),
                            },
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        )

    client, _ = make_client(responder)
    blockers = client.get_blockers("ENG-QUERIED")

    assert [b.identifier for b in blockers] == ["ENG-BLOCKER"]


def test_get_blockers_paginates():
    pages = [
        {
            "issue": {
                "inverseRelations": {
                    "nodes": [{"type": "blocks", "issue": _issue_node("ENG-1"), "relatedIssue": {}}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
                }
            }
        },
        {
            "issue": {
                "inverseRelations": {
                    "nodes": [{"type": "blocks", "issue": _issue_node("ENG-2"), "relatedIssue": {}}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        },
    ]

    def responder(request, n):
        return _ok(pages[n - 1])

    client, transport = make_client(responder)
    blockers = client.get_blockers("ENG-9")

    assert [b.identifier for b in blockers] == ["ENG-1", "ENG-2"]
    assert transport.sent_variables()[1]["after"] == "cursor-1"


# -- list_issues_in_state -----------------------------------------------------


def test_list_issues_in_state_maps_and_filters():
    def responder(request, n):
        body = json.loads(request.content)
        assert body["variables"]["teamKey"] == "ENG"
        assert body["variables"]["stateName"] == "In Review"
        return _ok(
            {
                "issues": {
                    "nodes": [_issue_node("ENG-1"), _issue_node("ENG-2")],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        )

    client, _ = make_client(responder)
    issues = client.list_issues_in_state("ENG", "In Review")
    assert [i.identifier for i in issues] == ["ENG-1", "ENG-2"]


# -- whoami -------------------------------------------------------------------


def test_whoami_returns_viewer_id():
    def responder(request, n):
        return _ok({"viewer": {"id": "user-abc-123"}})

    client, _ = make_client(responder)
    assert client.whoami() == "user-abc-123"


# -- set_state: resolution + caching ------------------------------------------


def test_set_state_resolves_and_caches_state_id():
    def responder(request, n):
        body = json.loads(request.content)
        if "ResolveWorkflowState" in body["query"]:
            assert body["variables"] == {"teamKey": "ENG", "stateName": "In Review"}
            return _ok({"workflowStates": {"nodes": [{"id": "state-uuid-1", "name": "In Review"}]}})
        assert "SetIssueState" in body["query"]
        assert body["variables"]["stateId"] == "state-uuid-1"
        return _ok({"issueUpdate": {"success": True}})

    client, transport = make_client(responder)
    client.set_state("ENG-142", "In Review")
    client.set_state("ENG-999", "In Review")

    queries = transport.sent_queries()
    resolve_calls = [q for q in queries if "ResolveWorkflowState" in q]
    update_calls = [q for q in queries if "SetIssueState" in q]
    assert len(resolve_calls) == 1, "second call must hit the cache, not re-resolve"
    assert len(update_calls) == 2


def test_set_state_no_matching_state_raises_linear_error():
    def responder(request, n):
        return _ok({"workflowStates": {"nodes": []}})

    client, _ = make_client(responder)
    with pytest.raises(linear.LinearError):
        client.set_state("ENG-142", "Nonexistent State")


def test_set_state_ambiguous_state_raises_linear_error():
    def responder(request, n):
        return _ok(
            {
                "workflowStates": {
                    "nodes": [
                        {"id": "state-1", "name": "Review"},
                        {"id": "state-2", "name": "Review"},
                    ]
                }
            }
        )

    client, _ = make_client(responder)
    with pytest.raises(linear.LinearError):
        client.set_state("ENG-142", "Review")


def test_set_state_rejects_non_identifier_issue_id():
    client, _ = make_client(lambda request, n: _ok({}))
    with pytest.raises(ValueError):
        client.set_state("nohyphenatall", "In Review")


# -- comment: idempotency guard -----------------------------------------------


def test_comment_success():
    def responder(request, n):
        body = json.loads(request.content)
        assert body["variables"]["issueId"] == "ENG-142"
        assert body["variables"]["body"] == "hello"
        return _ok({"commentCreate": {"success": True}})

    client, _ = make_client(responder)
    client.comment("ENG-142", "hello")  # must not raise


def test_comment_retries_reuse_the_same_idempotency_id():
    def responder(request, n):
        if n == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"errors": [{"message": "slow down"}]})
        return _ok({"commentCreate": {"success": True}})

    client, transport = make_client(responder)
    client.comment("ENG-142", "hello")

    ids = [v["id"] for v in transport.sent_variables()]
    assert len(ids) == 2
    assert ids[0] == ids[1], "retry must reuse the original client-generated id, not mint a new one"


def test_comment_failure_success_false_raises():
    def responder(request, n):
        return _ok({"commentCreate": {"success": False}})

    client, _ = make_client(responder)
    with pytest.raises(linear.LinearError):
        client.comment("ENG-142", "hello")


# -- errors --------------------------------------------------------------------


def test_graphql_errors_array_raises_linear_error_and_carries_errors():
    def responder(request, n):
        return httpx.Response(200, json={"errors": [{"message": "issue not found"}], "data": None})

    client, _ = make_client(responder)
    with pytest.raises(linear.LinearError) as exc_info:
        client.get_issue("ENG-404")
    assert exc_info.value.errors == [{"message": "issue not found"}]


# -- retries ---------------------------------------------------------------------


def test_retry_on_429_respects_retry_after_header():
    def responder(request, n):
        if n == 1:
            return httpx.Response(429, headers={"Retry-After": "2.5"}, json={"errors": [{"message": "rate limited"}]})
        return _ok({"viewer": {"id": "user-1"}})

    client, transport = make_client(responder)
    result = client.whoami()

    assert result == "user-1"
    assert len(transport.requests) == 2
    assert client._recorded_sleeps == [2.5]


def test_retry_on_5xx_uses_exponential_backoff_when_no_retry_after():
    def responder(request, n):
        if n <= 2:
            return httpx.Response(503, json={"errors": [{"message": "unavailable"}]})
        return _ok({"viewer": {"id": "user-1"}})

    client, transport = make_client(responder)
    result = client.whoami()

    assert result == "user-1"
    assert len(transport.requests) == 3
    assert client._recorded_sleeps == [0.5, 1.0]


def test_retry_exhausts_after_max_attempts_and_raises():
    def responder(request, n):
        return httpx.Response(429, headers={"Retry-After": "0"}, json={"errors": [{"message": "rate limited"}]})

    client, transport = make_client(responder)
    with pytest.raises(httpx.HTTPStatusError):
        client.whoami()

    assert len(transport.requests) == linear.MAX_ATTEMPTS == 4
    assert len(client._recorded_sleeps) == 3


def test_non_retryable_4xx_raises_immediately_without_sleeping():
    def responder(request, n):
        return httpx.Response(400, json={"errors": [{"message": "bad request"}]})

    client, transport = make_client(responder)
    with pytest.raises(httpx.HTTPStatusError):
        client.whoami()

    assert len(transport.requests) == 1
    assert client._recorded_sleeps == []


# -- parse_overrides: all four failure modes plus the two success paths -------


def _issue_with_description(description: str | None) -> linear.Issue:
    return linear.Issue(
        id="uuid-1",
        identifier="ENG-1",
        title="t",
        description=description,
        state_name="Todo",
        state_type="unstarted",
        assignee_name=None,
        labels=(),
        branch_name="eng-1",
        url="https://linear.app/x",
    )


ALLOWLIST = ["model-a", "model-b"]


def test_parse_overrides_absent_block_returns_empty_dict():
    issue = _issue_with_description("Just a normal description, no fenced block.")
    assert linear.parse_overrides(issue, ALLOWLIST) == {}


def test_parse_overrides_no_description_returns_empty_dict():
    issue = _issue_with_description(None)
    assert linear.parse_overrides(issue, ALLOWLIST) == {}


def test_parse_overrides_valid_block_parses():
    description = """
    Some notes.

    ```cairn
    model = "model-a"
    worker = "codex"
    max_review_iterations = 2
    ```

    More notes.
    """
    issue = _issue_with_description(description)
    overrides = linear.parse_overrides(issue, ALLOWLIST)
    assert overrides == {"model": "model-a", "worker": "codex", "max_review_iterations": 2}


def test_parse_overrides_malformed_toml_raises():
    description = """```cairn
    model = "unterminated string
    ```"""
    issue = _issue_with_description(description)
    with pytest.raises(linear.OverrideError, match="ENG-1"):
        linear.parse_overrides(issue, ALLOWLIST)


def test_parse_overrides_unknown_key_raises():
    description = """```cairn
    model = "model-a"
    bogus_key = "x"
    ```"""
    issue = _issue_with_description(description)
    with pytest.raises(linear.OverrideError, match="bogus_key"):
        linear.parse_overrides(issue, ALLOWLIST)


def test_parse_overrides_model_not_in_allowlist_raises():
    description = """```cairn
    model = "not-a-real-model"
    ```"""
    issue = _issue_with_description(description)
    with pytest.raises(linear.OverrideError, match="not-a-real-model"):
        linear.parse_overrides(issue, ALLOWLIST)


def test_parse_overrides_wrong_type_raises():
    description = """```cairn
    max_review_iterations = "two"
    ```"""
    issue = _issue_with_description(description)
    with pytest.raises(linear.OverrideError, match="max_review_iterations"):
        linear.parse_overrides(issue, ALLOWLIST)


def test_parse_overrides_bool_rejected_for_int_field():
    description = """```cairn
    max_review_iterations = true
    ```"""
    issue = _issue_with_description(description)
    with pytest.raises(linear.OverrideError, match="max_review_iterations"):
        linear.parse_overrides(issue, ALLOWLIST)
