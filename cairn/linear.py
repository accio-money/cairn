"""Thin, typed, synchronous client over Linear's GraphQL API.

Everywhere in this module (and the rest of cairn), `issue_id` means the Linear
*identifier* string, e.g. "ENG-142" -- matching store.py's convention (see
CLAUDE.md / store.py: `issue_id TEXT NOT NULL, -- Linear identifier, e.g.
ENG-142`), not Linear's internal UUID.

--------------------------------------------------------------------------
Schema confirmed against (fetched 2026-08-07):
  - https://raw.githubusercontent.com/linear/linear/master/packages/sdk/src/schema.graphql
    Linear's own SDK's generated schema file -- this is the introspection
    output of the live production API, checked into their public repo.
  - https://linear.app/developers/graphql (Linear's own public docs).
No live introspection was run against api.linear.app directly (no API key is
configured in this environment yet), but the SDK schema file *is* the result
of introspecting that same live API, published by Linear themselves, so the
field shapes below are the real, current shapes, not guesses.

Endpoint: POST https://api.linear.app/graphql
Auth header for a personal API key: `Authorization: <api_key>` (NOT "Bearer ...";
Bearer is only for OAuth2 access tokens). Confirmed via Linear's docs example:
  curl -H "Authorization: <API_KEY>" ... https://api.linear.app/graphql

Issue lookup by identifier:
  `Query.issue(id: String!): Issue!`
  id accepts either the internal UUID or the human identifier (e.g. "ENG-123")
  interchangeably. Confirmed two ways: (1) the schema's own convention -- every
  other *Id: String argument in the schema is explicitly documented "Can be a
  UUID or issue identifier (e.g., 'LIN-123')" (27 occurrences); (2) Linear's
  own docs give the example `issue(id: "BLA-123") { ... }` directly.

Listing issues in a state:
  `Query.issues(filter: IssueFilter, first: Int, after: String): IssueConnection!`
  `IssueFilter.team: TeamFilter { key: StringComparator }`
  `IssueFilter.state: WorkflowStateFilter { name: StringComparator }`
  `StringComparator.eq: String` for an exact match.
  `IssueConnection { nodes: [Issue!]!, pageInfo: { hasNextPage, endCursor } }`

Workflow state resolution (name -> id, scoped to a team):
  `Query.workflowStates(filter: WorkflowStateFilter, first: Int): WorkflowStateConnection!`
  same `team.key.eq` / `name.eq` filter shape as above.
  `WorkflowState { id: ID!, name: String!, team: Team! }`

Issue relations / blocker direction -- the one detail that's easy to get
backwards, so this is spelled out from the schema's own field docs verbatim:

  type IssueRelation {
    issue: Issue!         "The source issue whose relationship is being
                            described. This is the issue from which the
                            relation originates."
    relatedIssue: Issue!  "The target issue that the source issue is related
                            to. The relation type describes how the source
                            issue relates to this issue."
    type: String!         blocks | duplicate | related | similar
  }
  Issue.relations         "Relations associated with this issue"
                           -> relations where THIS issue is the source (`.issue`)
  Issue.inverseRelations  "Inverse relations associated with this issue"
                           -> relations where THIS issue is the target (`.relatedIssue`)

  So: the issues that BLOCK issue Y are found via
    Y.inverseRelations.nodes  where node.type == "blocks"  =>  yield node.issue
  node.issue is the *source* of that relation (the blocker); node.relatedIssue
  on that same node would just be Y itself. Reading `.relations` instead of
  `.inverseRelations`, or yielding `.relatedIssue` instead of `.issue`, would
  silently invert this into "issues Y blocks". See
  tests/test_linear.py::test_get_blockers_returns_source_not_target_and_filters_by_type.

Comments:
  `Mutation.commentCreate(input: CommentCreateInput!): CommentPayload!`
  `CommentCreateInput { id: String, issueId: String!, body: String! }`
  `id` is optional ("If none is provided, the backend will generate one") --
  supplying our own UUIDv4 up front is what makes commentCreate retry-safe
  (see "Retry safety of mutations" below).
  `Issue.comments(first, after, orderBy: PaginationOrderBy, ...): CommentConnection!`
  `Comment { id: ID!, body: String!, createdAt: DateTime!, user: User }`.
  `PaginationOrderBy` (`createdAt | updatedAt`) only picks the sort *field*,
  not direction -- the schema doesn't document which way "createdAt" order
  runs, so list_comments() doesn't rely on it and instead sorts client-side by
  createdAt descending, so "most recent comment" is unambiguous regardless of
  whatever order the API actually returns.

Changing an issue's state:
  `Mutation.issueUpdate(id: String!, input: IssueUpdateInput!): IssuePayload!`
  `IssueUpdateInput { stateId: String, ... }`
  `IssuePayload { issue: Issue, success: Boolean!, lastSyncId: Float! }`

whoami:
  `Query.viewer: User!`, `User { id: ID!, name: String!, email: String! }`

Retry safety of mutations:
  - issueUpdate (set_state) sets one field to one target value. Retrying it
    after an ambiguous failure (e.g. we never saw the response) just
    re-applies the same target state -- a no-op if the first attempt actually
    landed. Safe to retry.
  - commentCreate is NOT naturally idempotent -- a bare retry after an
    ambiguous failure could double-post the comment. We generate the `id`
    (UUIDv4) client-side *before* the first attempt and reuse the same id
    across retries, so a retried create either lands once or (if the first
    attempt already landed) is a no-op against the same comment id. Safe to
    retry *because* of this guard, not by default.
  - All queries (get_issue, list_issues_in_state, get_blockers, whoami,
    workflow-state resolution) are read-only and always safe to retry.
--------------------------------------------------------------------------
"""

from __future__ import annotations

import re
import textwrap
import time
import tomllib
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

LINEAR_API_URL = "https://api.linear.app/graphql"
MAX_ATTEMPTS = 4
_BACKOFF_BASE_SECONDS = 0.5

_ISSUE_FIELDS = """
    id
    identifier
    title
    description
    url
    branchName
    state { name type }
    assignee { name }
    labels(first: 50) { nodes { id name } }
"""

# WorkflowState.type's exact values, confirmed from the schema's own field doc:
# "One of \"triage\", \"backlog\", \"unstarted\", \"started\", \"completed\",
# \"canceled\", \"duplicate\"." Used by reconcile.py's blocker guard to decide
# whether a blocking issue counts as resolved, without depending on any
# particular state *name* (which workspaces can and do rename).
RESOLVED_STATE_TYPES = frozenset({"completed", "canceled", "duplicate"})


class LinearError(Exception):
    """Raised when Linear's GraphQL API returns a non-empty `errors` array."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        messages = "; ".join(str(e.get("message", e)) for e in errors)
        super().__init__(f"Linear API returned errors: {messages}")


class OverrideError(Exception):
    """Raised when an issue's ```cairn override block is malformed or invalid."""


@dataclass(frozen=True)
class Issue:
    id: str
    identifier: str
    title: str
    description: str | None
    state_name: str
    state_type: str
    assignee_name: str | None
    labels: tuple[str, ...]
    branch_name: str
    url: str

    @property
    def is_resolved(self) -> bool:
        """True if this issue's state counts as done for blocker-gating
        purposes (completed, canceled, or duplicate) -- see RESOLVED_STATE_TYPES."""
        return self.state_type in RESOLVED_STATE_TYPES


def _issue_from_node(node: dict[str, Any]) -> Issue:
    return Issue(
        id=node["id"],
        identifier=node["identifier"],
        title=node["title"],
        description=node.get("description"),
        state_name=node["state"]["name"],
        state_type=node["state"]["type"],
        assignee_name=node["assignee"]["name"] if node.get("assignee") else None,
        labels=tuple(label["name"] for label in node["labels"]["nodes"]),
        branch_name=node["branchName"],
        url=node["url"],
    )


def team_key_from_issue_id(issue_id: str) -> str:
    if "-" not in issue_id:
        raise ValueError(f"issue_id {issue_id!r} is not a Linear identifier like 'ENG-142'")
    return issue_id.rsplit("-", 1)[0]


@dataclass(frozen=True)
class Comment:
    id: str
    body: str
    created_at: str
    author_name: str | None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


class LinearClient:
    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._api_key = api_key
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=30.0)
        self._sleep = sleep
        self._state_id_cache: dict[tuple[str, str], str] = {}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "LinearClient":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- transport ---------------------------------------------------------

    def _execute(self, query: str, variables: dict[str, Any], *, retryable: bool) -> dict[str, Any]:
        headers = {"Authorization": self._api_key, "Content-Type": "application/json"}
        payload = {"query": query, "variables": variables}

        attempt = 0
        while True:
            attempt += 1
            response = self._client.post(LINEAR_API_URL, json=payload, headers=headers)

            transient = response.status_code == 429 or response.status_code >= 500
            if retryable and transient and attempt < MAX_ATTEMPTS:
                delay = _retry_after_seconds(response)
                if delay is None:
                    delay = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                self._sleep(delay)
                continue

            response.raise_for_status()
            body = response.json()
            errors = body.get("errors")
            if errors:
                raise LinearError(errors)
            if body.get("data") is None:
                raise LinearError([{"message": "Linear API response had neither `data` nor `errors`"}])
            return body["data"]

    # -- reads ---------------------------------------------------------------

    def get_issue(self, issue_id: str) -> Issue:
        query = f"""
        query GetIssue($id: String!) {{
          issue(id: $id) {{
            {_ISSUE_FIELDS}
          }}
        }}
        """
        data = self._execute(query, {"id": issue_id}, retryable=True)
        return _issue_from_node(data["issue"])

    def list_issues_in_state(self, team_key: str, state_name: str) -> list[Issue]:
        query = f"""
        query ListIssuesInState($teamKey: String!, $stateName: String!, $after: String) {{
          issues(
            filter: {{team: {{key: {{eq: $teamKey}}}}, state: {{name: {{eq: $stateName}}}}}}
            first: 100
            after: $after
          ) {{
            nodes {{ {_ISSUE_FIELDS} }}
            pageInfo {{ hasNextPage endCursor }}
          }}
        }}
        """
        issues: list[Issue] = []
        after: str | None = None
        while True:
            data = self._execute(
                query, {"teamKey": team_key, "stateName": state_name, "after": after}, retryable=True
            )
            connection = data["issues"]
            issues.extend(_issue_from_node(n) for n in connection["nodes"])
            page_info = connection["pageInfo"]
            if not page_info["hasNextPage"]:
                return issues
            after = page_info["endCursor"]

    def get_blockers(self, issue_id: str) -> list[Issue]:
        """Issues that `issue_id` is *blocked by* (see module docstring for direction proof)."""
        query = f"""
        query GetBlockers($id: String!, $after: String) {{
          issue(id: $id) {{
            inverseRelations(first: 50, after: $after) {{
              nodes {{
                type
                issue {{ {_ISSUE_FIELDS} }}
              }}
              pageInfo {{ hasNextPage endCursor }}
            }}
          }}
        }}
        """
        blockers: list[Issue] = []
        after: str | None = None
        while True:
            data = self._execute(query, {"id": issue_id, "after": after}, retryable=True)
            connection = data["issue"]["inverseRelations"]
            for node in connection["nodes"]:
                if node["type"] == "blocks":
                    # node["issue"] is the *source* of the relation, i.e. the
                    # blocker. node["relatedIssue"] (not fetched here -- we
                    # don't need it) would just be the queried issue itself.
                    blockers.append(_issue_from_node(node["issue"]))
            page_info = connection["pageInfo"]
            if not page_info["hasNextPage"]:
                return blockers
            after = page_info["endCursor"]

    def whoami(self) -> str:
        data = self._execute("query Whoami { viewer { id } }", {}, retryable=True)
        return data["viewer"]["id"]

    # -- writes ----------------------------------------------------------

    def _resolve_state_id(self, team_key: str, state_name: str) -> str:
        cache_key = (team_key, state_name)
        cached = self._state_id_cache.get(cache_key)
        if cached is not None:
            return cached

        query = """
        query ResolveWorkflowState($teamKey: String!, $stateName: String!) {
          workflowStates(filter: {team: {key: {eq: $teamKey}}, name: {eq: $stateName}}, first: 2) {
            nodes { id name }
          }
        }
        """
        data = self._execute(query, {"teamKey": team_key, "stateName": state_name}, retryable=True)
        nodes = data["workflowStates"]["nodes"]
        if not nodes:
            raise LinearError(
                [{"message": f"no workflow state named {state_name!r} found for team {team_key!r}"}]
            )
        if len(nodes) > 1:
            raise LinearError(
                [{"message": f"ambiguous workflow state name {state_name!r} for team {team_key!r}"}]
            )

        state_id = nodes[0]["id"]
        self._state_id_cache[cache_key] = state_id
        return state_id

    def list_comments(self, issue_id: str) -> list[Comment]:
        """All comments on an issue, most recent first (see module docstring:
        sorted client-side since the API's order direction isn't documented)."""
        query = f"""
        query GetComments($id: String!, $after: String) {{
          issue(id: $id) {{
            comments(first: 100, after: $after) {{
              nodes {{ id body createdAt user {{ name }} }}
              pageInfo {{ hasNextPage endCursor }}
            }}
          }}
        }}
        """
        comments: list[Comment] = []
        after: str | None = None
        while True:
            data = self._execute(query, {"id": issue_id, "after": after}, retryable=True)
            connection = data["issue"]["comments"]
            for node in connection["nodes"]:
                comments.append(
                    Comment(
                        id=node["id"],
                        body=node["body"],
                        created_at=node["createdAt"],
                        author_name=node["user"]["name"] if node.get("user") else None,
                    )
                )
            page_info = connection["pageInfo"]
            if not page_info["hasNextPage"]:
                break
            after = page_info["endCursor"]

        comments.sort(key=lambda c: c.created_at, reverse=True)
        return comments

    def set_state(self, issue_id: str, state_name: str) -> None:
        team_key = team_key_from_issue_id(issue_id)
        state_id = self._resolve_state_id(team_key, state_name)

        mutation = """
        mutation SetIssueState($id: String!, $stateId: String!) {
          issueUpdate(id: $id, input: {stateId: $stateId}) {
            success
          }
        }
        """
        # Safe to retry: see "Retry safety of mutations" in the module docstring.
        data = self._execute(mutation, {"id": issue_id, "stateId": state_id}, retryable=True)
        if not data["issueUpdate"]["success"]:
            raise LinearError([{"message": f"issueUpdate reported success=false for issue {issue_id}"}])

    def comment(self, issue_id: str, body: str) -> None:
        # Client-generated id is the idempotency guard -- see module docstring.
        comment_id = str(uuid.uuid4())
        mutation = """
        mutation CreateComment($id: String!, $issueId: String!, $body: String!) {
          commentCreate(input: {id: $id, issueId: $issueId, body: $body}) {
            success
          }
        }
        """
        data = self._execute(
            mutation, {"id": comment_id, "issueId": issue_id, "body": body}, retryable=True
        )
        if not data["commentCreate"]["success"]:
            raise LinearError([{"message": f"commentCreate reported success=false for issue {issue_id}"}])

    def comment_if_new(self, issue_id: str, body: str) -> bool:
        """comment(), but a no-op if `body` is already the issue's most recent
        comment -- makes posting safe to call twice (e.g. a phase re-run after
        a crash, or the same guard firing again) without duplicate comments.
        Returns whether it actually posted."""
        existing = self.list_comments(issue_id)
        if existing and existing[0].body == body:
            return False
        self.comment(issue_id, body)
        return True


# -- overrides -------------------------------------------------------------

_OVERRIDE_BLOCK_RE = re.compile(r"```cairn[ \t]*\r?\n(.*?)\r?\n?```", re.DOTALL)
_ALLOWED_OVERRIDE_KEYS = {"model", "worker", "max_review_iterations"}
_OVERRIDE_TYPES: dict[str, type] = {
    "model": str,
    "worker": str,
    "max_review_iterations": int,
}


def parse_overrides(issue: Issue, models_allowlist: Sequence[str]) -> dict[str, Any]:
    """Parse the ```cairn override block from an issue's description.

    A typo here must never fall back to an expensive default: any malformed,
    unrecognised, or out-of-allowlist override raises OverrideError naming the
    issue and the offending value, rather than silently ignoring the block.

    Note: `models_allowlist` is not part of the originally requested signature
    (`parse_overrides(issue) -> dict`) but is required to satisfy the stated
    rule "model not in the config allowlist -> raise" -- there is no allowlist
    without it.
    """
    if issue.description is None:
        return {}

    match = _OVERRIDE_BLOCK_RE.search(issue.description)
    if match is None:
        return {}

    raw = textwrap.dedent(match.group(1))
    try:
        overrides = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as e:
        raise OverrideError(f"issue {issue.identifier}: ```cairn override block is not valid TOML: {e}") from e

    unknown = set(overrides) - _ALLOWED_OVERRIDE_KEYS
    if unknown:
        raise OverrideError(f"issue {issue.identifier}: unknown override key(s) {sorted(unknown)}")

    for key, value in overrides.items():
        expected_type = _OVERRIDE_TYPES[key]
        if isinstance(value, bool) or not isinstance(value, expected_type):
            raise OverrideError(
                f"issue {issue.identifier}: override {key!r} must be a {expected_type.__name__}, "
                f"got {value!r}"
            )

    if "model" in overrides and overrides["model"] not in models_allowlist:
        raise OverrideError(
            f"issue {issue.identifier}: override model {overrides['model']!r} is not in the "
            f"configured allowlist {list(models_allowlist)}"
        )

    return overrides
