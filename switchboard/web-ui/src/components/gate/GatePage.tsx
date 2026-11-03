// 034 Task 6 (spec 2026-11-03-034 UI): Home's Gate tab (/?view=gate). The
// checklist: each check's title, how to check it, its latest result (note,
// evidence link, who and when) and a form to record pass or fail. A pass
// needs an evidence link (Core refuses one without, D3).
import { type FormEvent, useState } from "react";
import { type GateCheck, gateStamp, useGate, useRecordGate } from "../../api/gate";
import { plainError } from "../../lib/plainError";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";

const WHO: Record<string, string> = { operator: "you", orchestrator: "the orchestrator" };

function safeLink(url: string | null | undefined): string | null {
  return url && /^https?:\/\//i.test(url) ? url : null;
}

function Latest({ check }: { check: GateCheck }) {
  const r = check.latest;
  if (!r) return <p className="muted small">Not recorded yet.</p>;
  const link = safeLink(r.evidence_url);
  return (
    <p className="gate-latest small">
      <span className={`gate-result gate-${r.result}`}>{r.result === "pass" ? "Pass" : "Fail"}</span>{" "}
      {gateStamp(r.recorded_at)}, by {WHO[r.by] ?? r.by} via {r.via}
      {link && (
        <>
          {" · "}
          <a href={link} target="_blank" rel="noreferrer noopener">
            evidence
          </a>
        </>
      )}
      {r.note && <span className="gate-note"> · {r.note}</span>}
    </p>
  );
}

function RecordForm({ check }: { check: GateCheck }) {
  const record = useRecordGate();
  const [result, setResult] = useState<"pass" | "fail">("pass");
  const [note, setNote] = useState("");
  const [url, setUrl] = useState("");
  const id = `gate-${check.id}`;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    record.mutate(
      { checkId: check.id, body: { result, note, evidence_url: url.trim() || null } },
      {
        onSuccess: () => {
          setNote("");
          setUrl("");
        },
      },
    );
  };
  return (
    <form className="gate-form" onSubmit={submit} aria-label={`Record ${check.id}`}>
      <fieldset className="gate-choice">
        <legend className="sr-only">Result for {check.id}</legend>
        {(["pass", "fail"] as const).map((v) => (
          <label key={v}>
            <input type="radio" name={`${id}-result`} value={v} checked={result === v} onChange={() => setResult(v)} />{" "}
            {v === "pass" ? "Pass" : "Fail"}
          </label>
        ))}
      </fieldset>
      <label className="gate-field">
        <span>Evidence link{result === "pass" ? "" : " (optional)"}</span>
        <input
          type="url"
          inputMode="url"
          placeholder="https://github.com/…/pull/…"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          maxLength={500}
          required={result === "pass"}
        />
      </label>
      <label className="gate-field">
        <span>Note</span>
        <input type="text" value={note} onChange={(e) => setNote(e.target.value)} maxLength={1000} />
      </label>
      <button type="submit" disabled={record.isPending}>
        Record
      </button>
      {record.isError && (
        <p role="alert" className="small">
          {plainError(record.error)}
        </p>
      )}
    </form>
  );
}

export function GatePage() {
  const gate = useGate();
  const g = gate.data;
  return (
    <div className="home-page gate-page">
      <header className="page-head">
        <h1>Gate</h1>
      </header>
      <p className="muted small">
        034 is the gate before more autonomy: it passes when every check below has passed once against the live
        daemon, on real accounts. The newest result of each check counts.
      </p>
      {gate.isError && <ErrorNotice error={gate.error} onRetry={() => void gate.refetch()} />}
      {gate.isPending && <ListSkeleton rows={4} />}
      {g && (
        <>
          <p className="gate-score" data-passes={g.passes || undefined}>
            {g.passes ? `Gate passed: ${g.passed}/${g.total}` : `Gate ${g.passed}/${g.total}`}
            {" · "}
            <span className="muted">
              Interrupts today {g.interrupts.today} (target ≤ {g.interrupts.target})
            </span>
          </p>
          <ol className="gate-list">
            {g.checks.map((c) => (
              <li key={c.id} className="gate-check" aria-labelledby={`gate-${c.id}-title`}>
                <h2 id={`gate-${c.id}-title`} className="gate-check-title">
                  <span className="gate-id">{c.id}</span> {c.title}
                </h2>
                <p className="small">{c.how}</p>
                <Latest check={c} />
                <RecordForm check={c} />
              </li>
            ))}
          </ol>
        </>
      )}
    </div>
  );
}
