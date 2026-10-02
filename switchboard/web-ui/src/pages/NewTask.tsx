import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { useRepos } from "../api/queries";

/** Exactly one of these is sent: start and queue are never both true. */
type Then = "start" | "queue" | "draft";

export function NewTask() {
  const navigate = useNavigate();
  const repos = useRepos();
  const [title, setTitle] = useState("");
  const [repo, setRepo] = useState("");
  const [body, setBody] = useState("");
  const create = useMutation({
    mutationFn: (then: Then) =>
      unwrap(
        api.POST("/api/tasks", {
          body: {
            title: title.trim(),
            repo: repo || repos.data?.[0]?.alias || "",
            body,
            runtime: "claude",
            // The M2 behaviour (Builder); Task 10 adds the mode and persona pickers.
            mode: "code",
            start: then === "start",
            queue: then === "queue",
          },
        }),
      ),
    onSuccess: (task) => void navigate(`/tasks/${task.id}`),
  });
  const ready = title.trim() !== "" && (repo !== "" || Boolean(repos.data?.length));

  return (
    <section aria-labelledby="new-heading">
      <h2 id="new-heading">New task</h2>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ready) create.mutate("start");
        }}
      >
        <label>
          Title
          <input
            value={title}
            maxLength={200}
            required
            onChange={(event) => setTitle(event.target.value)}
          />
        </label>
        <label>
          Repository
          <select value={repo} onChange={(event) => setRepo(event.target.value)}>
            {(repos.data ?? []).map((r) => (
              <option key={r.alias} value={r.alias}>
                {r.alias} ({r.default_branch})
              </option>
            ))}
          </select>
        </label>
        {repos.isError && <p role="alert">{repos.error.message}</p>}
        {repos.data?.length === 0 && <p className="muted">No repositories configured.</p>}
        <label>
          What should the agent do?
          <textarea
            rows={8}
            maxLength={32000}
            value={body} onChange={(event) => setBody(event.target.value)} />
        </label>
        <div className="actions">
          <button type="submit" className="primary" disabled={!ready || create.isPending}>
            Start now
          </button>
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("queue")}
          >
            Add to queue
          </button>
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("draft")}
          >
            Save as draft
          </button>
        </div>
        {create.error && <p role="alert">{create.error.message}</p>}
      </form>
    </section>
  );
}
