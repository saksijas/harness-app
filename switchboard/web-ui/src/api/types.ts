import type { components } from "./schema";

type Schemas = components["schemas"];

export type Task = Schemas["TaskOut"];
export type Run = Schemas["RunOut"];
export type ActiveRun = Schemas["ActiveRunOut"];
export type Question = Schemas["QuestionOut"];
export type Mockup = Schemas["MockupOut"]; // mockups Task 6
export type ApiEvent = Schemas["EventOut"];
export type Message = Schemas["MessageOut"];
export type Overview = Schemas["OverviewOut"];
export type ActivityPage = Schemas["ActivityPage"];
export type ConversationPage = Schemas["ConversationPage"];
export type Files = Schemas["FilesOut"];
export type Capacity = Schemas["CapacityOut"];
export type Repo = Schemas["RepoOut"];
export type TaskDetail = Schemas["TaskDetailOut"];
export type RunDetail = Schemas["RunDetailOut"];
export type Me = Schemas["MeOut"];
export type NewTask = Schemas["NewTask"];

// personas (Task 9)
export type Persona = Schemas["PersonaOut"];
export type PersonaSpec = Schemas["PersonaSpec"];
export type PersonaPatch = Schemas["PersonaPatch"];
export type Plugin = Schemas["PluginOut"];
export type RepoSetupReport = Schemas["RepoSetupReport"];
export type Setup = Schemas["SetupOut"];
export type PersonaSnapshot = Schemas["PersonaSnapshotOut"];

// accounts and repos (M3c Task 12)
/** One account row. `fix_warning` is optional until the regenerated schema
 * has it: set when `fix` is only an override (a cooldown ends by itself). */
export type Account = Capacity["accounts"][number] & { fix_warning?: string | null };
export type GithubRepo = Schemas["GithubRepoOut"];
export type GithubRepos = Schemas["GithubReposOut"];
export type NewRepo = Schemas["NewRepo"];
/** `needs_root` and `root_steps` are optional until the regenerated schema
 * has them: server mode, registered, but no task starts until root runs them. */
export type AddRepoStatus = Omit<Schemas["RepoAddStatusOut"], "state"> & {
  state: Schemas["RepoAddStatusOut"]["state"] | "needs_root";
  root_steps?: string[] | null;
};

// M3c github login
export type GithubStatus = Schemas["GithubStatusOut"];

// M4 Task 19: delivery read models (plan review I8: the field is `delivery`).
export type Delivery = Schemas["DeliveryOut"];
export type Step = Schemas["StepOut"];
export type PlanVersion = Schemas["PlanVersionOut"];
export type Output = Schemas["OutputOut"];
export type Candidate = Schemas["CandidateOut"];
export type Validation = Schemas["ValidationOut"];
export type Receipt = Schemas["ReceiptOut"];
export type Verdict = Schemas["VerdictRowOut"];
export type PublicationOp = Schemas["PublicationOpOut"];
export type Pr = Schemas["PrOut"];
export type Delivered = Schemas["DeliveredOut"];
export type ValidationCommand = Schemas["ValidationCommandOut"];
export type CreatedTask = Schemas["CreatedTaskOut"];
// end M4 Task 19

// M4L Task 12: Linear status, inbox rows and a task's Linear block.
export type LinearStatus = Schemas["LinearStatusOut"];
export type LinearIssue = Schemas["LinearIssueOut"];
export type LinearLink = Schemas["LinearLinkOut"];
export type LinearOp = Schemas["LinearOpOut"];
// end M4L Task 12

// M4b Task 16: stack reviews (web/stack_models.py; summaries in web/models.py).
export type StackReview = Schemas["StackReviewOut"];
export type StackReviewItem = Schemas["StackReviewItemOut"];
export type StackSnapshot = Schemas["StackSnapshotOut"];
export type StackSnapshotSummary = Schemas["StackSnapshotSummaryOut"];
export type StackPr = Schemas["StackPrOut"];
export type StackCombined = Schemas["StackCombinedOut"];
export type StackFinding = Schemas["StackFindingOut"];
export type StackRefusal = Schemas["StackRefusalOut"];
export type NewStackReview = Schemas["NewStackReviewIn"];
// end M4b Task 16

// M4R Task 13: a task's Health (usage against caps, stalls, hook runs) and
// a run's heartbeat line.
export type TaskHealth = Schemas["TaskHealthOut"];
export type TaskBudget = Schemas["TaskBudgetOut"];
export type BudgetPart = Schemas["BudgetPartOut"];
export type TopRun = Schemas["TopRunOut"];
export type StallRow = Schemas["StallOut"];
export type HookRun = Schemas["HookRunOut"];
export type RunHeartbeat = Schemas["RunHeartbeatOut"];
// end M4R Task 13

// M5 Task 11: the executor of a delivery, its graph position and the
// acceptance table (web/models.py, Task 9). All fields are Core's rows.
export type Executor = Schemas["ExecutorOut"];
export type WaitingOn = Schemas["WaitingOnOut"];
export type GraphOut = Schemas["GraphOut"];
export type GraphNode = Schemas["GraphNodeOut"];
export type GraphPoint = Schemas["GraphPointOut"];
export type ExecutorStatus = Schemas["ExecutorStatusOut"];
export type AcceptanceCheck = Schemas["AcceptanceCheckOut"];
// end M5 Task 11

// chat approvals: approval cards (core/approvals.py). Every field is Core's;
// `description` is the agent's own words (text only).
export type ApprovalCardData = Schemas["CardOut"];
export type ApprovalGroupData = Schemas["GroupOut"];
export type ApprovalNotice = Schemas["NoticeOut"];
export type Approvals = Schemas["ApprovalsOut"];
// end chat approvals

// repolish Task 15: the one Inbox (sb/inbox.py, GET /api/inbox/items).
export type InboxItem = Schemas["InboxItemOut"];
export type InboxItems = Schemas["InboxItemsOut"];
// end repolish Task 15

// P2 Task 4: the PR watcher
export type PrWatch = Schemas["PrWatchOut"];
export type PrWatchLine = Schemas["PrWatchLineOut"];
// end P2 Task 4
// 081: the CI watcher's table
export type CiView = Schemas["CiOut"];
export type CiCheck = Schemas["CiCheckOut"];
// end 081

// P2c Task 7: helper agents on the task page
export type HelperRow = Schemas["HelperOut"];
export type HelperOf = Schemas["HelperOfOut"];
export type HelperText = Schemas["HelperTextOut"];
// end P2c Task 7

// P2e Task 3: a task's pipeline stage and its one next action
export type Stage = Schemas["StageOut"];
export type NextAction = Schemas["NextActionOut"];
// end P2e Task 3

// P2e Task 5: Home and the Tasks list (sb/web/home_api.py)
export type Home = Schemas["HomeOut"];
export type ReadyRow = Schemas["ReadyOut"];
export type TaskRowData = Schemas["TaskRowOut"];
export type TaskList = Schemas["TaskListOut"];
// end P2e Task 5

// P2b Task 10: GitHub issues status, inbox rows and a task's GitHub block.
export type GitHubIssuesStatus = Schemas["GitHubIssuesStatusOut"];
export type GitHubIssue = Schemas["GitHubIssueOut"];
export type GitHubIssueLink = Schemas["GitHubIssueLinkOut"];
export type GitHubIssueOp = Schemas["GitHubIssueOpOut"];
// end P2b Task 10

// P5a Task 8: the Improve page (sb/web/improve_api.py)
export type Idea = Schemas["FindingOut"];
// end P5a Task 8
// 032 Task 4: the Research Scout's proposals and studies
export type Proposal = Schemas["ProposalOut"];
export type Study = Schemas["StudyOut"];
export type Pref = Schemas["PrefOut"]; // 033 Task 4
export type LadderRow = Schemas["LadderOut"]; // 033 Task 4
// end 032 Task 4

// Plan docs PR (sb/web/plans_api.py)
export type LivePlan = Schemas["LivePlanOut"];
export type DocsPr = Schemas["DocsPrOut"];
// end Plan docs PR

// Pair Task 16: the shared task card (sb/web/cards.py)
export type Card = Schemas["TaskCardOut"];
export type CardAction = Schemas["CardActionOut"];
export type CardStep = Schemas["CardStepOut"];
export type CardChild = Schemas["CardChildOut"];
// end Pair Task 16

// Pair Task 17: Home as a board (sb/web/board_api.py)
export type Board = Schemas["BoardOut"];
export type BoardColumn = keyof Board["columns"];
// end Pair Task 17

// Pair Task 24
export type DecisionRow = Schemas["DecisionRowOut"];
export type Integrations = Schemas["IntegrationsOut"];
// Connectors Task 8
export type ConnectorRow = Schemas["ConnectorRowOut"];
export type ConnectorApprovals = Schemas["ConnectorApprovalsOut"];
export type ConnectorApproval = Schemas["ConnectorApprovalOut"];
// end Connectors Task 8
export type McpInstall = Schemas["McpInstallOut"]; // 049 Task 10
// end Pair Task 24
// Pair Task 23
export type WorktreeRow = Schemas["WorktreeRowOut"];
// end Pair Task 23
// Pair Task 21
export type Feed = Schemas["FeedOut"];
export type FeedThread = Schemas["FeedThreadOut"];
export type FeedEntry = Schemas["FeedEntryOut"];
// end Pair Task 21
// workspace Task 5: the workspace tree (sb/web/workspace_api.py)
export type WorkspaceTree = Schemas["WorkspaceTreeOut"];
export type TreeRepo = Schemas["TreeRepoOut"];
export type TreeWorktree = Schemas["TreeWorktreeOut"];
export type TreeSession = Schemas["SessionOut"];
// end workspace Task 5
// workspace Task 6: a run's transcript (sb/web/transcript_api.py)
export type TranscriptEntry = Schemas["TranscriptEntryOut"];
export type TranscriptPage = Schemas["TranscriptPage"];
// end workspace Task 6
// workspace Task 7: Take over and Hand back (sb/web/workspace_api.py)
export type Control = Schemas["ControlOut"];
// end workspace Task 7
// workspace Task 8: the worktree panel (sb/web/worktree_detail_api.py)
export type WorktreeDetail = Schemas["WorktreeDetailOut"];
export type WorktreeFileDiff = Schemas["FileDiffOut"];
// end workspace Task 8
// workspace Task 9: a file's window (sb/web/worktree_detail_api.py)
export type FileView = Schemas["FileViewOut"];
// end workspace Task 9
