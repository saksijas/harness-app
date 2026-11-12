// 086 T3 (spec §3, R17-R24): a task's changes. Every changed file, collapsed;
// a file's diff is fetched when it is opened. Core flags a file the approved
// plan does not name ("Outside the plan", advisory: it never blocks anything);
// with no approved plan the page says so and flags nothing. Unified below
// 1024 px; at 1024 px and up split by default, with a Unified / Split toggle
// remembered per browser (every storage read and write in try/catch).
import { useMemo, useState } from "react";
import { useParams } from "react-router";
import { filesText, outsideCount, outsideText, useChanges, useFileDiff, type ChangedFile } from "../api/changes";
import { useIsDesktop } from "../components/AppShell";
import { DiffView, type DiffMode } from "../components/DiffView";
import { NamedIcon } from "../components/icons";
import { ErrorNotice, Notice, plainError } from "../components/Notice";
import { PageHeader } from "../components/PageHeader";
import { CardSkeleton, ListSkeleton } from "../components/Skeleton";
import { VirtualList } from "../components/VirtualList";
import { Badge, Button, EmptyState } from "../components/ui";
import { parseUnified } from "../lib/diff";
import { sizeText } from "../lib/transcript";

export const DIFF_MODE_KEY = "sb.changes.diffMode";

function readMode(): DiffMode {
  try {
    return window.localStorage.getItem(DIFF_MODE_KEY) === "unified" ? "unified" : "split";
  } catch {
    return "split";
  }
}

function useDiffMode(): [DiffMode, (m: DiffMode) => void] {
  const [mode, setMode] = useState<DiffMode>(readMode);
  const pick = (m: DiffMode) => {
    setMode(m);
    try {
      window.localStorage.setItem(DIFF_MODE_KEY, m);
    } catch {
      // storage blocked: the choice lasts for this page only
    }
  };
  return [mode, pick];
}

export function Changes() {
  const { taskId = "" } = useParams();
  const desktop = useIsDesktop();
  const [mode, setMode] = useDiffMode();
  const shown: DiffMode = desktop ? mode : "unified";
  const changes = useChanges(taskId);
  const header = <PageHeader back={{ to: `/tasks/${taskId}`, label: "Task" }} title="Changes" />;

  if (changes.isPending)
    return (
      <div className="chg-page">
        {header}
        <CardSkeleton label="Loading the changes" />
      </div>
    );
  if (!changes.data)
    return (
      <div className="chg-page">
        {header}
        <div role="alert">
          <EmptyState
            size="page"
            title="Couldn't load the changes"
            body={plainError(changes.error)}
            action={<Button onClick={() => void changes.refetch()}>Retry</Button>}
          />
        </div>
      </div>
    );
  const d = changes.data;
  const outside = outsideCount(d);
  return (
    <div className="chg-page">
      {header}
      {changes.isError && <ErrorNotice error={changes.error} onRetry={() => void changes.refetch()} />}
      <div className="chg-summary">
        <p className="chg-counts" data-testid="changes-summary">
          {filesText(d.total)}
          {outside !== null && (
            <>
              {" · "}
              <strong>{outsideText(d, outside, { unit: true })}</strong>
            </>
          )}
        </p>
        {desktop && d.files.length > 0 && (
          <div className="tasks-filters" role="group" aria-label="Diff layout">
            <button type="button" className="inbox-filter" aria-pressed={mode === "unified"} onClick={() => setMode("unified")}>
              Unified
            </button>
            <button type="button" className="inbox-filter" aria-pressed={mode === "split"} onClick={() => setMode("split")}>
              Split
            </button>
          </div>
        )}
      </div>
      {d.plan ? (
        <p className="muted small">{`Compared with plan v${d.plan.version} (${d.plan.path}). The flag is a hint for review; it blocks nothing.`}</p>
      ) : (
        <p className="muted small">No approved plan to compare with</p>
      )}
      {d.error && <Notice tone="warning">{`Couldn't read the branch: ${d.error}`}</Notice>}
      {d.files.length === 0 ? (
        !d.error && <EmptyState title="No changes yet" body="Files show here once an agent changes something on this branch." />
      ) : d.files.length > 100 ? (
        <VirtualList
          className="chg-files"
          label="Changed files"
          items={d.files.map((file, index) => ({ file, index }))}
          estimate={52}
          render={({ file, index }) => <FileRow key={file.path} taskId={taskId} file={file} index={index} mode={shown} />}
        />
      ) : (
        <ul className="chg-files" aria-label="Changed files">
          {d.files.map((f, i) => (
            <FileRow key={f.path} taskId={taskId} file={f} index={i} mode={shown} />
          ))}
        </ul>
      )}
      {d.total > d.files.length && (
        <p className="muted small">{`Showing the first ${d.files.length} of ${d.total} files.`}</p>
      )}
    </div>
  );
}

function FileRow({ taskId, file, index, mode }: { taskId: string; file: ChangedFile; index: number; mode: DiffMode }) {
  const [open, setOpen] = useState(false);
  const body = `chg-body-${index}`; // a path is agent text: never an id
  return (
    <li className="chg-file" data-outside={file.outside_plan === true || undefined}>
      <button type="button" className="ui-b chg-file-head" aria-expanded={open} aria-controls={open ? body : undefined} onClick={() => setOpen((o) => !o)}>
        <span className="chg-chevron" aria-hidden="true" data-open={open || undefined}>
          <NamedIcon name="chevron" size={16} />
        </span>
        <span className="chg-path">{file.path}</span>
        <span className="chg-counts muted small">
          {file.untracked ? (
            "new, not committed"
          ) : (
            <>
              <span aria-label={`${file.added ?? 0} added`}>+{file.added ?? "?"}</span>{" "}
              <span aria-label={`${file.deleted ?? 0} removed`}>−{file.deleted ?? "?"}</span>
            </>
          )}
        </span>
        {file.outside_plan === true && <Badge tone="attention">Outside the plan</Badge>}
      </button>
      {open && (
        <div className="chg-body" id={body}>
          <FileBody taskId={taskId} path={file.path} mode={mode} />
        </div>
      )}
    </li>
  );
}

function FileBody({ taskId, path, mode }: { taskId: string; path: string; mode: DiffMode }) {
  const got = useFileDiff(taskId, path, true);
  const parsed = useMemo(() => (got.data && !got.data.binary ? parseUnified(got.data.diff) : null), [got.data]);
  if (got.isError) return <ErrorNotice error={got.error} title="Couldn't load the diff" onRetry={() => void got.refetch()} />;
  if (!got.data) return <ListSkeleton rows={4} label="Loading the diff" />;
  if (got.data.binary || !parsed) return <p className="muted">A binary file: there is no text diff.</p>;
  return (
    <>
      <DiffView diff={parsed} mode={mode} label={`Diff of ${path}`} />
      {got.data.truncated && <p className="muted small">{`The diff is ${sizeText(got.data.bytes)}; the first 1 MB is shown.`}</p>}
    </>
  );
}
