"""Every GraphQL document Switchboard sends to Linear (M4L spec §2, §6).

One constant per operation; operation names start with ``Sb``. The client
sends only documents from ``OPERATIONS`` and only the three ``MUTATIONS``
(each journaled by the outbox). Field and filter names follow Linear's
public schema and are checked against the live API by the opt-in live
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

WORKSPACE = """
query SbWorkspace($label: String!) {
  teams(first: 100) { nodes { key states { nodes { name } } } }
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
}

# The only writes Switchboard ever sends (spec §6): each has a linear_ops row
# committed before the call.
MUTATIONS = frozenset({"SbCommentCreate", "SbIssueUpdateState", "SbAttachmentCreate"})
