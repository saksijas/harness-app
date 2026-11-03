// 047 Task 8 (operator 2026-11-03): opening Jam always shows a clean new
// jam: a repo picker and an empty composer. The first message creates the
// jam; it shows in the sidebar at once and the URL becomes /jam/<id>.
import { useState } from "react";
import { useNavigate } from "react-router";
import { useStartJam } from "../../api/jams";
import { useRepos } from "../../api/queries";
import { ErrorNotice } from "../Notice";
import { JamComposer } from "./JamComposer";
import { jamPath } from "./JamSidebar";

export function NewJam() {
  const repos = useRepos();
  const start = useStartJam();
  const navigate = useNavigate();
  const aliases = (repos.data ?? []).map((r) => r.alias);
  const [repo, setRepo] = useState<string>("");
  const chosen = repo || aliases[0] || "";
  return (
    <section className="jam-main jam-new-screen" aria-label="New jam">
      <header className="jam-head">
        <h1>New jam</h1>
        <label className="jam-repo">
          <span className="muted small">Repository</span>
          <select value={chosen} onChange={(e) => setRepo(e.target.value)} aria-label="Repository">
            {aliases.map((a) => (
              <option key={a} value={a}>
                {a}
              </option>
            ))}
          </select>
        </label>
      </header>
      <div className="jam-empty muted">
        <p>Think out loud about {chosen || "a repository"}. The jam agent reads its code and changes nothing.</p>
        <p className="small">When you are ready, turn the conversation into a spec, a note or a roadmap item.</p>
      </div>
      {start.isError && <ErrorNotice error={start.error} title="Could not start the jam" />}
      <JamComposer
        placeholder="What do you want to jam on?"
        disabled={aliases.length === 0 ? "Add a repo in Settings first" : null}
        busy={start.isPending}
        onSend={async (text) => {
          const id = await start.mutateAsync({ repo: chosen, text });
          navigate(jamPath(id));
        }}
      />
    </section>
  );
}
