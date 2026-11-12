// 087 T9 (spec §5 R26, §8 R37): one doc version's pages. A row per page (its
// state, why it failed or waits, what held it back), "Open" in a new tab
// (GET /api/doc-pages/{id}, which redirects to `<id>/<page>.html`, so the
// pages' links to each other work), the Share block in Core's words with a
// copy button, and the source's other versions. The page shows the job's
// states: paused (the Diagrammer persona archived), waiting (no account, the
// day's cap), skipped by the version's cap (Make pages puts it back), a
// withheld brief (finding kinds and places only, never the matched text) and
// a soft-flagged brief (Core's banner; export refuses it).
import { useState } from "react";
import { Link, useParams } from "react-router";
import { toast } from "sonner";
import {
  PAGE_NAMES,
  docHref,
  openHref,
  shareText,
  useDocPages,
  useMakePages,
  type DocPage,
  type DocVersion,
} from "../api/docPages";
import { ErrorNotice, Notice } from "../components/Notice";
import { PageHeader } from "../components/PageHeader";
import { ListSkeleton } from "../components/Skeleton";
import { StatusPill } from "../components/StatusPill";
import { NamedIcon, type IconName } from "../components/icons";
import { Badge, Button, EmptyState, Row } from "../components/ui";
import { relativeTime } from "../lib/chatTime";
import type { Pill } from "../lib/status";

const DOC_ID = /^(plan|jam):([A-Za-z0-9][A-Za-z0-9._-]{0,127}):([A-Za-z0-9][A-Za-z0-9._-]{0,63})$/;

/** The parts of a doc id, or null for one Core would refuse. */
export function parseDocId(docId: string): { source_kind: "plan" | "jam"; source_id: string; version: string } | null {
  const m = DOC_ID.exec(docId);
  return m ? { source_kind: m[1] as "plan" | "jam", source_id: m[2]!, version: m[3]! } : null;
}

const waiting = (p: DocPage) => p.state === "queued" && (p.reason ?? "").startsWith("waiting");

/** A page's state as a pill: icon plus word, never colour alone. */
export function pillOfPage(p: DocPage, paused: boolean): Pill {
  const pill = (key: Pill["key"], word: string, tone: Pill["tone"], icon: IconName, pulse = false): Pill => ({ key, word, tone, icon, pulse });
  switch (p.state) {
    case "ready": return pill("done", "Ready", "success", "check");
    case "running": return pill("working", "Making", "working", "spinner", true);
    case "failed": return pill("failed", "Failed", "danger", "x");
    case "skipped": return pill("cancelled", "Skipped", "neutral", "pause");
    case "withheld": return pill("stuck", "Held back", "danger", "alert");
    default:
      if (paused) return pill("waiting", "Paused", "attention", "pause");
      return waiting(p) ? pill("waiting", "Waiting", "attention", "clock") : pill("up_next", "Queued", "neutral", "clock");
  }
}

const KIND_WORDS = (kind: string) => kind.replace(/_/g, " ");

/** What the row's line says under the page name. */
function metaOf(p: DocPage, paused: boolean): string | null {
  if (p.state === "queued" && paused) return "Waits until the job runs again.";
  if (p.state === "withheld") return `Held back: ${p.findings.length} ${p.findings.length === 1 ? "finding" : "findings"}`;
  if (p.state === "ready" && p.ready_at) return `Made ${relativeTime(p.ready_at)}`;
  return p.reason ?? null;
}

const PAGE_ICON: Record<DocPage["page"], IconName> = { briefing: "read", spec: "plan", review: "eye", questions: "question" };

function PageRow({ p, paused }: { p: DocPage; paused: boolean }) {
  const meta = metaOf(p, paused);
  return (
    <li className="dp-page" data-page={p.page} data-state={p.state}>
      <Row
        status={<StatusPill status={pillOfPage(p, paused)} />}
        title={
          <span className="dp-page-name">
            <NamedIcon name={PAGE_ICON[p.page]} size={16} />
            {PAGE_NAMES[p.page]}
          </span>
        }
        meta={meta}
        action={
          p.url ? (
            <a className="ui-btn" data-variant="secondary" href={openHref(p)} target="_blank" rel="noopener noreferrer" aria-label={`Open the ${PAGE_NAMES[p.page].toLowerCase()} in a new tab`}>
              Open
            </a>
          ) : undefined
        }
      />
      {p.findings.length > 0 && (
        <div className="dp-findings">
          {p.banner && <p className="dp-banner">{p.banner}</p>}
          <ul className="dp-kinds" aria-label="Findings by kind">
            {p.finding_kinds.map((k) => (
              <li key={k}>
                <Badge tone={p.state === "withheld" ? "danger" : "attention"}>{KIND_WORDS(k)}</Badge>
              </li>
            ))}
          </ul>
          <ul className="dp-places" aria-label="Where">
            {p.findings.map((f, i) => (
              <li key={i}>
                {KIND_WORDS(f.kind)} in {f.location}
              </li>
            ))}
          </ul>
        </div>
      )}
    </li>
  );
}

function CopyCommand({ command }: { command: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      variant="secondary"
      aria-label={copied ? "Copied" : `Copy command: ${command}`}
      onClick={() => {
        void navigator.clipboard?.writeText(command).then(
          () => setCopied(true),
          () => setCopied(false),
        );
      }}
    >
      {copied ? "Copied" : "Copy command"}
    </Button>
  );
}

/** R37: Core's share line per page, the command to copy, or why export refuses. */
function Share({ doc }: { doc: DocVersion }) {
  const shown = doc.pages.filter((p) => p.state === "ready");
  if (shown.length === 0) return null;
  return (
    <section className="dp-share" aria-labelledby="dp-share-h">
      <h2 id="dp-share-h">Share</h2>
      <p className="muted">
        Export writes the page to a folder after checking it again. Then ask Claude Code to publish the file as a claude.ai artifact. Switchboard never publishes a page itself.
      </p>
      <ul className="dp-share-list">
        {shown.map((p) => {
          const text = shareText(p);
          return (
            <li key={p.id}>
              <h3>{PAGE_NAMES[p.page]}</h3>
              {text && p.share_command ? (
                <div className="dp-share-line">
                  <p>
                    {p.share} (<code>{p.share_command}</code>)
                  </p>
                  <CopyCommand command={p.share_command} />
                </div>
              ) : (
                <p className="dp-refused">
                  <Badge tone="attention">Export refused</Badge> {p.export_refused}
                </p>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Versions({ docs, current }: { docs: DocVersion[]; current: string }) {
  if (docs.length < 2) return null;
  return (
    <section className="dp-versions" aria-labelledby="dp-versions-h">
      <h2 id="dp-versions-h">Versions</h2>
      <ul>
        {docs.map((d) => (
          <li key={d.doc_id}>
            {d.doc_id === current ? (
              <Row title={d.label} meta={d.latest ? "This version · latest" : "This version · older version"} />
            ) : (
              <Row to={docHref(d.doc_id)} title={d.label} meta={d.latest ? "Latest" : "Older version"} />
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function DocPages() {
  const { docId = "" } = useParams();
  const parts = parseDocId(docId);
  const list = useDocPages({ doc_id: docId }, parts !== null);
  const make = useMakePages();

  const backOf = (kind: "plan" | "jam", sourceId: string) =>
    kind === "plan" ? { to: `/tasks/${sourceId}`, label: "Task" } : { to: "/jam", label: "Jam" };

  if (!parts)
    return (
      <section className="dp-page-view">
        <EmptyState size="page" title="Not a doc" body="This link does not name a doc's pages." action={<Link to="/tasks">Go to Tasks</Link>} />
      </section>
    );
  const back = backOf(parts.source_kind, parts.source_id);
  if (list.isPending) return <ListSkeleton label="Loading the pages" />;
  if (list.isError)
    return (
      <section className="dp-page-view">
        <ErrorNotice error={list.error} title="Could not load the pages" onRetry={() => void list.refetch()} />
      </section>
    );
  if (list.data === null)
    return (
      <section className="dp-page-view">
        <EmptyState
          size="page"
          title="Doc pages are off"
          body="Turn them on with doc_pages.enabled in the config, and doc_pages: {enabled: true} on the repo."
          action={<Link to={back.to}>Back to the {back.label.toLowerCase()}</Link>}
        />
      </section>
    );
  const data = list.data;
  const doc = data.docs.find((d) => d.doc_id === docId);
  const paused = data.paused ?? null;
  const askMake = () =>
    make.mutate(parts, {
      onSuccess: () => toast.success("Pages asked for. They are made in the background."),
    });

  if (!doc)
    return (
      <section className="dp-page-view">
        <PageHeader back={back} title="Doc pages" sentence={`No pages for this version yet.`} />
        {paused && <PausedNotice paused={paused} />}
        <EmptyState
          title="No pages yet"
          body={
            data.repo_enabled === false
              ? "Doc pages are off for this repo."
              : "Pages are made when a plan is asked for approval or a jam output is published. Make pages asks for them now."
          }
          action={
            data.repo_enabled ? (
              <Button variant="primary" loading={make.isPending} onClick={askMake}>
                Make pages
              </Button>
            ) : undefined
          }
        />
        {make.isError && <ErrorNotice error={make.error} title="Could not make the pages" />}
        <Versions docs={data.docs} current={docId} />
      </section>
    );

  const usd = `$${doc.usd.toFixed(2)}`;
  return (
    <section className="dp-page-view">
      <PageHeader
        back={back}
        title={doc.title}
        sentence={`${doc.label} · ${doc.repo} · ${usd}${doc.latest ? "" : " · older version"}`}
        action={
          doc.makeable && data.repo_enabled ? (
            <Button variant="primary" loading={make.isPending} onClick={askMake}>
              Make pages
            </Button>
          ) : undefined
        }
      />
      {paused && <PausedNotice paused={paused} />}
      {doc.latest && doc.cap_spent && (
        <Notice tone="warning" title="This version's cap is spent">
          Its pages cost {usd}. Raise <code>doc_pages.per_version_usd</code> in the settings to make the rest.
        </Notice>
      )}
      {!doc.latest && (
        <Notice tone="info">
          This is an older version. <Link to={docHref(data.docs[0]!.doc_id)}>Open the latest</Link>
        </Notice>
      )}
      {make.isError && <ErrorNotice error={make.error} title="Could not make the pages" />}
      <ul className="dp-pages" aria-label="Pages">
        {doc.pages.map((p) => (
          <PageRow key={p.id} p={p} paused={paused !== null} />
        ))}
      </ul>
      <Share doc={doc} />
      <Versions docs={data.docs} current={docId} />
    </section>
  );
}

function PausedNotice({ paused }: { paused: string }) {
  return (
    <Notice tone="warning" title="Doc pages are paused" action={<Link to="/settings/agents">Agents settings</Link>}>
      {paused.charAt(0).toUpperCase() + paused.slice(1)}.
    </Notice>
  );
}
