import type { ReactNode } from "react";
import type { StackFinding as Finding } from "../api/types";
import { isGithubUrl, shortSha } from "../lib/stack";

/** M4b Task 16 (ruling S6): a link only when the API's URL field is an
 * https://github.com/ link; otherwise (null included) the same content as
 * plain text. Nothing else on the stack pages makes an anchor to GitHub. */
export function GhLink({ url, children }: { url: string | null | undefined; children: ReactNode }) {
  if (!isGithubUrl(url)) return <span>{children}</span>;
  return (
    <a href={url} rel="noreferrer noopener" target="_blank">
      {children}
    </a>
  );
}

function location(f: Finding): string | null {
  if (!f.file) return null;
  if (f.line_start === null) return f.file;
  const end = f.line_end !== null && f.line_end !== f.line_start ? `-${f.line_end}` : "";
  return `${f.file}:${f.line_start}${end}`;
}

/** One finding or note. Every field is agent-written: React text only (no
 * Markdown, no HTML), links only from `permalink` and `commit_url`. */
export function StackFinding({ finding }: { finding: Finding }) {
  const where = location(finding);
  const d = finding.details;
  const technical =
    Boolean(d.evidence || d.acceptance_criterion || d.required_correction) ||
    d.required_tests.length > 0;
  const severity = finding.kind === "note" ? "Note" : (finding.severity ?? "Finding");
  return (
    <div className="stack-finding">
      <div className="row">
        <span className={`badge${finding.severity === "Critical" ? " danger" : ""}`}>{severity}</span>
        <span className="muted small">{finding.ref}</span>
      </div>
      <p className="plain">{finding.summary_plain}</p>
      {(where || finding.commit_sha) && (
        <p className="small">
          {where && (
            <code>
              <GhLink url={finding.permalink}>{where}</GhLink>
            </code>
          )}
          {where && finding.commit_sha && " · "}
          {finding.commit_sha && (
            <>
              {"commit "}
              <code>
                <GhLink url={finding.commit_url}>{shortSha(finding.commit_sha)}</GhLink>
              </code>
            </>
          )}
        </p>
      )}
      {technical && (
        <details>
          <summary>Details</summary>
          <dl className="facts">
            {d.evidence && (
              <>
                <dt>Evidence</dt>
                <dd className="plain">{d.evidence}</dd>
              </>
            )}
            {d.acceptance_criterion && (
              <>
                <dt>Acceptance criterion</dt>
                <dd className="plain">{d.acceptance_criterion}</dd>
              </>
            )}
            {d.required_correction && (
              <>
                <dt>Required correction</dt>
                <dd className="plain">{d.required_correction}</dd>
              </>
            )}
            {d.required_tests.length > 0 && (
              <>
                <dt>Required tests</dt>
                <dd>
                  <ul>
                    {d.required_tests.map((t, i) => (
                      <li key={i} className="plain">
                        {t}
                      </li>
                    ))}
                  </ul>
                </dd>
              </>
            )}
          </dl>
        </details>
      )}
    </div>
  );
}
