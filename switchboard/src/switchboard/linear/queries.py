"""Every GraphQL document Switchboard sends to Linear (M4L spec §2, §6).

One constant per operation; operation names start with ``Sb``. The client
sends only documents from ``OPERATIONS`` and only the ``MUTATIONS`` below
(the outbox journals three; 082's ``SbIssueCreate`` is journaled by the
ticket judge, an event committed before the call). Field and filter names
follow Linear's public schema and are checked against the live API by the opt-in live
checklist; the fake server asserts each request's text equals these
constants, so a drifted query fails tests.
"""

VIEWER = """
query SbViewer { viewer { id name email } organization { urlKey name } }
""".strip()

_ISSUE_FIELDS = """
id identifier title url updatedAt
state { id name type }
team { id key }
project { id name }
assignee { id }
labels(first: 50) { nodes { id name updatedAt } }
""".strip()

DISCOVER = f"""
query SbDiscover($filter: IssueFilter!, $after: String) {{
  issues(first: 50, after: $after, orderBy: updatedAt, filter: $filter) {{
    nodes {{ {_ISSUE_FIELDS} }}
    pageInfo {{ hasNextPage endCursor }}
  }}
}}
""".strip()

_DETAIL_FIELDS = f"""
{_ISSUE_FIELDS}
description
createdAt
creator {{ id }}
comments(last: 100, orderBy: createdAt) {{
  nodes {{ id body createdAt user {{ id name }} botActor {{ name }} }}
}}
history(last: 50, orderBy: createdAt) {{
  nodes {{ id createdAt actor {{ id name }} addedLabelIds }}
  pageInfo {{ hasPreviousPage }}
}}
""".strip()

ISSUE = f"query SbIssue($id: String!) {{ issue(id: $id) {{ {_DETAIL_FIELDS} }} }}"

TRACKED = f"""
query SbTracked($ids: [ID!]!) {{
  issues(first: 50, filter: {{ id: {{ in: $ids }} }}) {{ nodes {{ {_DETAIL_FIELDS} }} }}
}}
""".strip()

TEAM_STATES = """
query SbTeamStates($id: String!) {
  team(id: $id) { states { nodes { id name type position } } }
}
""".strip()

# 091 Task 7 fix: each team's id and name too (create_issue's team lookup)
WORKSPACE = """
query SbWorkspace($label: String!) {
  teams(first: 100) { nodes { id key name states { nodes { name } } } }
  issueLabels(first: 20, filter: { name: { eqIgnoreCase: $label } }) { nodes { name } }
}
""".strip()

# M4L wave-1 fixes (I4): the author and the key's user, in one request.
COMMENT_EXISTS = """
query SbComment($id: String!) { comment(id: $id) { id user { id } } viewer { id } }
""".strip()

COMMENT_CREATE = """
mutation SbCommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) { success comment { id } }
}
""".strip()

ISSUE_STATE = """
query SbIssueState($id: String!) { issue(id: $id) { state { id type } team { id } } }
""".strip()

ISSUE_UPDATE_STATE = """
mutation SbIssueUpdateState($id: String!, $stateId: String!) {
  issueUpdate(id: $id, input: { stateId: $stateId }) {
    success issue { state { id name type position } }
  }
}
""".strip()

ATTACHMENTS = """
query SbAttachments($id: String!) {
  issue(id: $id) { attachments(first: 100) { nodes { url } } }
}
""".strip()

ATTACHMENT_CREATE = """
mutation SbAttachmentCreate($input: AttachmentCreateInput!) {
  attachmentCreate(input: $input) { success attachment { id } }
}
""".strip()

# 082 (spec 2026-11-12-082 D3, D6): the ticket judge's candidates (one
# team's open issues created after `since`, newest first) and its one write.
TICKET_CANDIDATES = f"""
query SbTicketCandidates($team: String!, $since: DateTimeOrDuration!) {{
  teams(first: 1, filter: {{ key: {{ eq: $team }} }}) {{ nodes {{ id key
    issues(first: 100, orderBy: createdAt, filter: {{ createdAt: {{ gt: $since }},
      state: {{ type: {{ nin: ["completed", "canceled"] }} }} }}) {{
      nodes {{ {_ISSUE_FIELDS} description createdAt }}
    }}
  }} }}
}}
""".strip()

ISSUE_CREATE = f"""
mutation SbIssueCreate($input: IssueCreateInput!) {{
  issueCreate(input: $input) {{ success issue {{ {_ISSUE_FIELDS} }} }}
}}
""".strip()
# end 082

OPERATIONS: dict[str, str] = {
    "SbViewer": VIEWER,
    "SbDiscover": DISCOVER,
    "SbIssue": ISSUE,
    "SbTracked": TRACKED,
    "SbTeamStates": TEAM_STATES,
    "SbWorkspace": WORKSPACE,
    "SbComment": COMMENT_EXISTS,
    "SbCommentCreate": COMMENT_CREATE,
    "SbIssueState": ISSUE_STATE,
    "SbIssueUpdateState": ISSUE_UPDATE_STATE,
    "SbAttachments": ATTACHMENTS,
    "SbAttachmentCreate": ATTACHMENT_CREATE,
    "SbTicketCandidates": TICKET_CANDIDATES,  # 082
    "SbIssueCreate": ISSUE_CREATE,  # 082
}

# The only writes Switchboard ever sends (spec §6): each has a linear_ops row
# committed before the call.
MUTATIONS = frozenset(
    {"SbCommentCreate", "SbIssueUpdateState", "SbAttachmentCreate", "SbIssueCreate"}
)
