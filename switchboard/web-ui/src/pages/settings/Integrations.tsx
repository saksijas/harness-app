// Pair Task 24: Settings -> Integrations (replaces Connections). GitHub with
// its per-repo checks, Linear, GitHub issues, Telegram (status only: no new
// connect flow), MCP servers and a link to Accounts. Every name, slug and
// detail comes from the server and is shown as React text.
import { Link } from "react-router";
import { useIntegrations, useMcpInstalls, useQuestionRouting, useRefreshIntegrations } from "../../api/queries";
import type { Integrations as IntegrationsData } from "../../api/types";
import { GitHubIssuesCard } from "../../components/GitHubIssuesCard"; // P2b Task 10
import { GithubLogin } from "../../components/GithubLogin"; // M3c github login
import { LinearCard } from "../../components/LinearCard"; // M4L Task 12
import { ErrorNotice } from "../../components/Notice";
import { SnapshotStatus } from "../../components/SnapshotStatus"; // 083 S2
// 086 T7
import { useNotifyHealth, useSendTest, testLine, tooSoon, type NotifyCheck } from "../../api/notify";
import { Badge, Button, type Tone } from "../../components/ui";
// end 086 T7

const PUSH = { yes: "Can push", no: "Cannot push", unknown: "Unknown" } as const;
const PROTECTION = { protected: "Protected", unprotected: "Not protected", unreadable: "Could not read" } as const;

function ago(at: string | null): string {
  if (!at) return "never";
  const d = new Date(at);
  return Number.isNaN(d.getTime()) ? "never" : d.toLocaleString();
}

function GithubRepos({ repos }: { repos: IntegrationsData["github"]["repos"] }) {
  if (repos.length === 0) return null;
  return (
    <table className="integrations-table small" aria-label="GitHub repository checks">
      <thead>
        <tr>
          <th scope="col">Repository</th>
          <th scope="col">Push</th>
          <th scope="col">Protection</th>
          <th scope="col">Detail</th>
        </tr>
      </thead>
      <tbody>
        {repos.map((r) => (
          <tr key={r.alias}>
            <td data-label="Repository">
              {r.alias} <span className="muted">{r.slug}</span>
            </td>
            <td data-label="Push">{PUSH[r.push]}</td>
            <td data-label="Protection">{PROTECTION[r.protection]}</td>
            <td data-label="Detail" className="integrations-detail">
              {r.detail}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function McpTable({ rows }: { rows: IntegrationsData["mcp"] }) {
  if (rows.length === 0) {
    return <p className="muted">No MCP servers are defined or pinned for any repository.</p>;
  }
  return (
    <table className="integrations-table small" aria-label="MCP servers">
      <thead>
        <tr>
          <th scope="col">Repo</th>
          <th scope="col">Runtime</th>
          <th scope="col">Server</th>
          <th scope="col">Pinned</th>
          <th scope="col">allow_mcp</th>
          <th scope="col">Last used</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={`${r.repo}/${r.runtime}/${r.name}`}>
            <td data-label="Repo">{r.repo}</td>
            <td data-label="Runtime">{r.runtime}</td>
            <td data-label="Server">
              {r.name}
              {!r.defined && <span className="muted"> (not on the default branch)</span>}
            </td>
            <td data-label="Pinned">{r.pinned ? "Pinned" : "Not pinned"}</td>
            <td data-label="allow_mcp">{r.allow_mcp ? "on" : "off"}</td>
            <td data-label="Last used">{ago(r.last_used_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

// Connectors Task 8: the subscription connectors and where each loads.
function scopeText(scope: string): string {
  if (scope === "orchestrator") return "Orchestrator (your own chat session)";
  return scope.startsWith("repo:") ? `Planner and builder of ${scope.slice(5)}` : scope;
}

function ConnectorsTable({ rows }: { rows: IntegrationsData["connectors"] | undefined }) {
  if (!rows || rows.length === 0) {
    return (
      <p className="muted">
        No subscription connectors are listed (connectors: in switchboard.yaml).
      </p>
    );
  }
  return (
    <table className="integrations-table small" aria-label="Subscription connectors">
      <thead>
        <tr>
          <th scope="col">Connector</th>
          <th scope="col">Runtime</th>
          <th scope="col">Loads in</th>
          <th scope="col">Last used</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={`${r.runtime}/${r.name}/${r.scope}`}>
            <td data-label="Connector">{r.name}</td>
            <td data-label="Runtime">{r.runtime}</td>
            <td data-label="Loads in">{scopeText(r.scope)}</td>
            <td data-label="Last used">{ago(r.last_used_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
// end Connectors Task 8

// 049 Task 10: MCP servers installed from chat, per scope.
function InstalledMcp() {
  const q = useMcpInstalls("active");
  const rows = q.data?.installs ?? [];
  return (
    <section aria-labelledby="installed-mcp-heading" className="card mcp-status">
      <h2 id="installed-mcp-heading">Installed from chat</h2>
      {q.isError && <ErrorNotice tone="info" error={q.error} prefix="Installed servers could not be read: " />}
      {rows.length === 0 ? (
        <p className="muted">No MCP server is installed from chat. Ask the orchestrator to install one.</p>
      ) : (
        <table className="integrations-table small" aria-label="Servers installed from chat">
          <thead>
            <tr>
              <th scope="col">Server</th>
              <th scope="col">Loads in</th>
              <th scope="col">Tools</th>
              <th scope="col">Since</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.id}>
                <td data-label="Server">{r.name}</td>
                <td data-label="Loads in">{r.scope_label}</td>
                <td data-label="Tools">{r.tools?.length ?? 0}</td>
                <td data-label="Since">{ago(r.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="muted small">To remove one, ask the orchestrator in chat; you approve it on the card.</p>
    </section>
  );
}
// end 049 Task 10

// orchestrator first: workers' questions the orchestrator answered versus
// the ones that reached the operator.
function QuestionRouting() {
  const q = useQuestionRouting();
  const d = q.data;
  return (
    <section aria-labelledby="questions-heading" className="card question-routing">
      <h2 id="questions-heading">Agents' questions</h2>
      {q.isError && <ErrorNotice tone="info" error={q.error} prefix="Question counts could not be read: " />}
      {d && (
        <>
          <p>
            Last {d.days} days: the orchestrator answered {d.orchestrator_answered}; {d.reached_operator} reached
            you.
          </p>
          <p className="muted small">
            {d.escalated} were escalated with a reason; {d.by_kind.ask?.operator ?? 0} were composed tasks' questions to
            you.
          </p>
        </>
      )}
    </section>
  );
}
// end orchestrator first

/* 086 T7 (spec §7, R48, R49): Telegram's health, from Core's checks, the last
   test and "Send a test" (one a minute; Core answers 429 sooner). */
const CHECK_TONE: Record<NotifyCheck["status"], Tone> = {
  ok: "success",
  info: "info",
  warn: "attention",
  fail: "danger",
};
const CHECK_WORD: Record<NotifyCheck["status"], string> = {
  ok: "OK",
  info: "Info",
  warn: "Warning",
  fail: "Failing",
};

function TelegramHealth() {
  const send = useSendTest();
  const q = useNotifyHealth();
  const h = q.data;
  const line = testLine(h?.last_test);
  const off = h?.checks.some((c) => c.id === "configured" && c.status === "info") ?? false;
  return (
    <div className="notify-health">
      <h3 id="notify-health-heading">Notifications</h3>
      {q.isError && <ErrorNotice tone="info" error={q.error} prefix="Notification health could not be read: " />}
      {h && (
        <ul className="notify-checks" aria-labelledby="notify-health-heading">
          {h.checks.map((c) => (
            <li key={c.id} className="notify-check">
              <Badge tone={CHECK_TONE[c.status]}>{CHECK_WORD[c.status]}</Badge>
              <span>{c.words}</span>
            </li>
          ))}
        </ul>
      )}
      {line && <p className="muted small notify-last-test">Last test: {line}</p>}
      {h && !off && (
        <div className="notify-test">
          <Button loading={send.isPending} onClick={() => send.mutate()}>
            Send a test
          </Button>
          {send.isError &&
            (tooSoon(send.error) ? (
              <p className="muted small" role="status">
                One test a minute. Try again shortly.
              </p>
            ) : (
              <ErrorNotice tone="info" error={send.error} prefix="The test was not sent: " />
            ))}
        </div>
      )}
    </div>
  );
}
/* end 086 T7 */

export function Integrations() {
  const q = useIntegrations();
  const refresh = useRefreshIntegrations(); // 083 S2
  const data = q.data;
  return (
    <section className="integrations">
      <GithubLogin />
      {q.isError && <ErrorNotice tone="info" error={q.error} prefix="Integrations could not be read: " onRetry={() => void q.refetch()} />} {/* 083 T7 */}
      {/* 083 S2: the repository checks are a snapshot */}
      {(data || refresh.isError) && (
        <section className="card" aria-label="Repository checks">
          {data && (
            <SnapshotStatus
              asOf={data.as_of}
              refreshing={data.refreshing}
              refreshError={data.refresh_error}
              busy={refresh.isPending} onRefresh={() => refresh.mutate()} />
          )}
          {refresh.isError && <ErrorNotice tone="info" error={refresh.error} prefix="Couldn't refresh: " />}
          {data && <GithubRepos repos={data.github.repos} />}
        </section>
      )}
      {/* end 083 */}
      <LinearCard />
      <GitHubIssuesCard />
      <section aria-labelledby="telegram-heading" className="card telegram-status">
        <h2 id="telegram-heading">Telegram</h2>
        {data && (
          <>
            <p>
              {data.telegram.configured ? "The bot is set up." : "Telegram isn't set up."}{" "}
              {data.telegram.chat_bound ? "A chat is bound." : "No chat is bound."}
            </p>
            <p className="muted small">Last message sent: {ago(data.telegram.last_sent_at)}</p>
          </>
        )}
        <TelegramHealth /> {/* 086 T7 */}
      </section>
      <section aria-labelledby="mcp-heading" className="card mcp-status">
        <h2 id="mcp-heading">MCP servers</h2>
        {data && <McpTable rows={data.mcp} />}
      </section>
      <InstalledMcp /> {/* 049 Task 10 */}
      {/* Connectors Task 8 */}
      <section aria-labelledby="connectors-heading" className="card connectors-status">
        <h2 id="connectors-heading">Subscription connectors</h2>
        <p className="muted small">
          Reads run unasked; every write waits for your Allow.
        </p>
        {data && <ConnectorsTable rows={data.connectors} />}
      </section>
      {/* end Connectors Task 8 */}
      <QuestionRouting /> {/* orchestrator first */}
      <section className="card" aria-labelledby="int-accounts-heading">
        <h2 id="int-accounts-heading">Accounts</h2>
        <p>
          {/* Pair Task 17 (review minor 9): a control, so a 44px tap target on touch */}
          <Link className="tap-link" to={data?.accounts_href ?? "/settings/accounts"}>
            Capacity and health of your agent accounts
          </Link>
        </p>
      </section>
    </section>
  );
}
