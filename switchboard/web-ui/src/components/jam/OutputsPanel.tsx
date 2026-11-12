// 047 Task 8 (spec §5, §6, §8): the jam's drafts. Spec / Note / Roadmap item
// ask the agent for a draft; the latest version shows as markdown, with a
// version picker, a diff against the version before it, Publish (a draft
// PR, through Core), Send as task (to the orchestrator), Download .md and
// the PR link. Revise puts the composer in "revising" mode.
import { useState } from "react";
import { ApiError } from "../../api/client";
import {
  downloadUrl,
  useJamDistil,
  useJamPublish,
  useJamSend,
  useJamVersions,
  type JamDetail,
  type JamKind,
  type JamOutput,
} from "../../api/jams";
import { Markdown } from "../../lib/markdown";
/* 087 T9 */
import { Link } from "react-router";
import { Button } from "../ui";
import { docHref, pagesLineText, useDocPages, useMakePages, type DocPagesList } from "../../api/docPages";
/* end 087 T9 */
import { useConfirm } from "../ConfirmDialog";
import { ErrorNotice } from "../Notice";
import { chipText, diffLines } from "./jamText";

const KINDS: { kind: JamKind; label: string }[] = [
  { kind: "spec", label: "Spec" },
  { kind: "note", label: "Note" },
  { kind: "roadmap", label: "Roadmap item" },
];

/** The publish's "confirm these findings" refusal: what to show (the
 * error's own text, ApiError reads the detail's message) and the digest to
 * send back. */
function findingsOf(error: unknown): { text: string; digest: string } | null {
  if (!(error instanceof ApiError) || !error.detail || typeof error.detail !== "object") return null;
  const d = error.detail as { code?: unknown; findings_digest?: unknown };
  return d.code === "findings" && typeof d.findings_digest === "string"
    ? { text: String(error), digest: d.findings_digest }
    : null;
}

/* 087 T9 (R26): one output version's doc pages: a line to them, or Make
 * pages on a draft (a draft gets none until asked, R23). Nothing while doc
 * pages are off (`docs` null) or the repo is not opted in. */
function DocPagesLine({ docs, shown, readOnly }: { docs: DocPagesList | null | undefined; shown: JamOutput; readOnly: boolean }) {
  const make = useMakePages();
  if (!docs || docs.repo_enabled === false) return null;
  const doc = docs.docs.find((d) => d.source_id === shown.output_id && d.version === String(shown.version));
  if (doc)
    return (
      <p className="dp-line">
        <Link to={docHref(doc.doc_id)}>{pagesLineText(doc) ?? "Pages · not ready yet"} ›</Link>
      </p>
    );
  if (readOnly || shown.status !== "draft" || shown.unformatted) return null;
  const asked = make.isSuccess;
  return (
    <div className="dp-line">
      <Button
        loading={make.isPending}
        disabled={asked}
        onClick={() => make.mutate({ source_kind: "jam", source_id: shown.output_id, version: String(shown.version) })}
      >
        {asked ? "Pages asked for" : "Make pages"}
      </Button>
      {make.isError && <ErrorNotice error={make.error} title="Could not make the pages" />}
    </div>
  );
}
/* end 087 T9 */

function Draft({
  jamId,
  output,
  readOnly,
  onRevise,
  docs, // 087 T9
}: {
  jamId: string;
  output: JamOutput;
  readOnly: boolean;
  onRevise: (o: JamOutput) => void;
  docs?: DocPagesList | null; // 087 T9
}) {
  const versions = useJamVersions(jamId, output.output_id);
  const all = versions.data ?? [output];
  const [picked, setPicked] = useState<number | null>(null);
  const [diff, setDiff] = useState(false);
  const shown = all.find((v) => v.version === (picked ?? output.version)) ?? output;
  const before = all.find((v) => v.version === shown.version - 1) ?? null;
  const publish = useJamPublish(jamId);
  const send = useJamSend(jamId);
  const { confirm, dialog } = useConfirm();
  const doPublish = async () => {
    try {
      await publish.mutateAsync({ outputId: shown.output_id, version: shown.version });
    } catch (error) {
      const f = findingsOf(error);
      if (!f) return;
      const ok = await confirm({
        title: "Publish with these findings?",
        consequence: f.text,
        confirmLabel: "Publish anyway",
      });
      if (ok) await publish.mutateAsync({ outputId: shown.output_id, version: shown.version, allow: f.digest });
    }
  };
  return (
    <article className="jam-draft" aria-label={`${output.kind} ${output.title}`}>
      <header className="jam-draft-head">
        <h3>{shown.title}</h3>
        <span className="jam-chip" data-unformatted={shown.unformatted || undefined}>
          {chipText(shown)}
        </span>
      </header>
      <div className="jam-draft-tools">
        <label>
          <span className="sr-only">Version</span>
          <select
            aria-label="Version"
            value={shown.version}
            onChange={(e) => setPicked(Number(e.target.value))}
          >
            {all.map((v) => (
              <option key={v.version} value={v.version}>
                v{v.version}
              </option>
            ))}
          </select>
        </label>
        {before && (
          <button type="button" aria-pressed={diff} onClick={() => setDiff((d) => !d)}>
            Diff
          </button>
        )}
        <a className="button" href={downloadUrl(jamId, shown)} download>
          Download .md
        </a>
        {shown.pr_url && (
          <a className="button" href={shown.pr_url} target="_blank" rel="noreferrer">
            Open PR
          </a>
        )}
      </div>
      {diff && before ? (
        <pre className="jam-diff" aria-label={`Changes from v${before.version}`}>
          {diffLines(before.markdown, shown.markdown).map((l, i) => (
            <span key={i} className={`jam-diff-${l.kind}`}>
              {l.kind === "add" ? "+ " : l.kind === "del" ? "- " : "  "}
              {l.text}
              {"\n"}
            </span>
          ))}
        </pre>
      ) : (
        <div className="jam-draft-body">
          <Markdown text={shown.markdown} />
        </div>
      )}
      {!readOnly && (
        <div className="jam-draft-actions">
          <button type="button" onClick={() => onRevise(output)} disabled={shown.unformatted}>
            Revise
          </button>
          <button
            type="button"
            className="primary"
            onClick={() => void doPublish()}
            disabled={shown.unformatted || publish.isPending}
          >
            {publish.isPending ? "Publishing…" : "Publish"}
          </button>
          <button
            type="button"
            onClick={() => send.mutate({ outputId: shown.output_id, version: shown.version })}
            disabled={shown.unformatted || send.isPending}
          >
            Send as task
          </button>
        </div>
      )}
      <DocPagesLine docs={docs} shown={shown} readOnly={readOnly} /> {/* 087 T9 */}
      {publish.isError && !findingsOf(publish.error) && (
        <ErrorNotice error={publish.error} title="Could not publish" />
      )}
      {send.isError && <ErrorNotice error={send.error} title="Could not send" />}
      {send.isSuccess && <p className="muted small">Sent to the orchestrator.</p>}
      {dialog}
    </article>
  );
}

export function OutputsPanel({
  jam,
  onRevise,
}: {
  jam: JamDetail;
  onRevise: (o: JamOutput) => void;
}) {
  const distil = useJamDistil(jam.jam.jam_id);
  const docs = useDocPages({ jam_id: jam.jam.jam_id }); /* 087 T9 */
  const readOnly = Boolean(jam.jam.archived_at);
  const answering = jam.state === "running" || jam.state === "quiet" || jam.state === "waiting";
  return (
    <aside className="jam-outputs" aria-label="Outputs">
      <h2 className="jam-outputs-head">Outputs</h2>
      {!readOnly && (
        <div className="jam-distil" role="group" aria-label="Write a draft">
          {KINDS.map((k) => (
            <button
              key={k.kind}
              type="button"
              disabled={jam.distilling || answering || distil.isPending}
              onClick={() => distil.mutate(k.kind)}
            >
              {k.label}
            </button>
          ))}
        </div>
      )}
      {jam.distilling && <p className="muted small">Writing a draft…</p>}
      {distil.isError && <ErrorNotice error={distil.error} title="Could not ask for a draft" />}
      {jam.outputs.length === 0 && !jam.distilling && (
        <p className="muted small">No drafts yet. Ask for one when the idea is ready.</p>
      )}
      {[...jam.outputs].reverse().map((o) => (
        <Draft key={o.output_id} jamId={jam.jam.jam_id} output={o} readOnly={readOnly} onRevise={onRevise} docs={docs.data} /* 087 T9 */ />
      ))}
    </aside>
  );
}
