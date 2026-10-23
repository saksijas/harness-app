// 031 Task 10: a composed task's notebook on its page. The text is Core's
// render (GET /api/tasks/{id}/notebook): its agents' summaries are agent-
// written, so it is plain text in a <pre> (React escapes it), never Markdown
// or HTML, and nothing on the panel can be clicked or edited. The render is
// capped at 8 KB (compose/notebook.NOTEBOOK_MAX_BYTES); the size says how
// close it is.
import { useTaskNotebook } from "../api/queries";
import { ErrorNotice } from "./Notice";
import { ListSkeleton } from "./Skeleton";

const MAX_BYTES = 8 * 1024;

/** "3.1 KB of 8 KB" (bytes under a kilobyte as "512 B of 8 KB"). */
export function sizeText(bytes: number): string {
  const size = bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`;
  return `${size} of ${MAX_BYTES / 1024} KB`;
}

export function NotebookPanel({ taskId }: { taskId: string }) {
  const notebook = useTaskNotebook(taskId);
  return (
    <section className="card notebook" aria-label="Notebook">
      <h2 className="notebook-head">
        Notebook
        {notebook.data && <span className="muted small">read-only · {sizeText(notebook.data.bytes)}</span>}
      </h2>
      {notebook.isPending && <ListSkeleton rows={3} />}
      {notebook.isError && <ErrorNotice error={notebook.error} />}
      {notebook.data && <pre className="notebook-text">{notebook.data.text}</pre>}
    </section>
  );
}
