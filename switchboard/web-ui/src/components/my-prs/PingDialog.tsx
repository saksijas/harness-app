// 090 Task 7 (spec §5): the Ping sheet. Each requested reviewer who has a
// mapped Slack person is picked already; a reviewer with no match gets a
// picker, and that pick is sent as `remember` so the next PR knows it. The
// repeat guard's 409 ("Pinged Ana 1 h ago") becomes a confirm step in the
// sheet (not a second modal on top of it); "Ping again" resends with
// confirm:true. A Slack error stays on its person.
import { useState } from "react";
import { toast } from "sonner";
import { ApiError } from "../../api/client";
import { type PrCard, type Person, useMyPrsPeople, usePing, type PingResult } from "../../api/myPrs";
import { ErrorNotice, Notice } from "../Notice";
import { Sheet } from "../Sheet";
import { Badge, Button } from "../ui";

export function PingDialog({ card, onClose }: { card: PrCard; onClose: () => void }) {
  const people = useMyPrsPeople(true).data;
  const list: Person[] = people?.people ?? [];
  const mapped = people?.mapped ?? {};
  const byId = new Map(list.map((p) => [p.id, p]));
  const nameOf = (id: string) => byId.get(id)?.display ?? id;

  const [ids, setIds] = useState<string[]>(() =>
    card.requested.map((l) => mapped[l]).filter((id): id is string => Boolean(id)),
  );
  const [remember, setRemember] = useState<Record<string, string>>({});
  const [note, setNote] = useState("");
  const [again, setAgain] = useState<string | null>(null);
  const [results, setResults] = useState<PingResult[] | null>(null);
  const [off, setOff] = useState<string | null>(null);
  const ping = usePing(card.number);

  const unmapped = card.requested.filter((l) => !mapped[l]);
  const add = (id: string, login?: string) => {
    if (!id) return;
    setIds((cur) => (cur.includes(id) ? cur : [...cur, id]));
    if (login) setRemember((r) => ({ ...r, [login]: id }));
  };
  const toggle = (id: string) => setIds((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]));
  const addable = list.filter((p) => !ids.includes(p.id));

  function send(confirm: boolean) {
    setAgain(null);
    setOff(null);
    const used = Object.fromEntries(Object.entries(remember).filter(([, id]) => ids.includes(id)));
    ping.mutate(
      { slack_user_ids: ids, note: note.trim() || null, confirm, remember: used },
      {
        onSuccess: (r) => {
          setResults(r);
          if (r.length > 0 && r.every((x) => x.ok)) {
            toast.success(`Pinged ${r.map((x) => nameOf(x.slack_user_id)).join(", ")}.`);
            onClose();
          } else {
            // pinged people leave the selection, so Send ping does not message them twice
            const sent = new Set(r.filter((x) => x.ok).map((x) => x.slack_user_id));
            setIds((cur) => cur.filter((id) => !sent.has(id)));
          }
        },
        onError: (e) => {
          const text = e instanceof ApiError && typeof e.detail === "string" ? e.detail : null;
          if (e instanceof ApiError && e.status === 409 && text?.startsWith("Ping is off")) setOff(text);
          else if (e instanceof ApiError && e.status === 409 && text?.startsWith("Pinged ")) setAgain(text);
        },
      },
    );
  }

  const plainFailure =
    ping.isError && !again && !off ? <ErrorNotice error={ping.error} /> : null;

  return (
    <Sheet open onOpenChange={(open) => !open && onClose()} title={`Ping about #${card.number}`}>
      <div className="my-ping">
        <p className="muted small">{card.title}</p>
        <fieldset className="my-ping-people">
          <legend>Who to ping</legend>
          {ids.length === 0 && <p className="muted small">Nobody picked yet.</p>}
          {ids.map((id) => (
            <label key={id} className="my-ping-person">
              <input type="checkbox" checked onChange={() => toggle(id)} />
              <span>{nameOf(id)}</span>
            </label>
          ))}
        </fieldset>
        {unmapped.map((login) => (
          <label key={login} className="my-ping-pick">
            <span>Slack person for {login}</span>
            <select value="" onChange={(e) => add(e.target.value, login)}>
              <option value="">Pick a person</option>
              {addable.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.display}
                </option>
              ))}
            </select>
          </label>
        ))}
        <label className="my-ping-pick">
          <span>Add a person</span>
          <select value="" onChange={(e) => add(e.target.value)}>
            <option value="">Pick a person</option>
            {addable.map((p) => (
              <option key={p.id} value={p.id}>
                {p.display}
              </option>
            ))}
          </select>
        </label>
        <label className="my-ping-pick">
          <span>Note (optional)</span>
          <textarea value={note} maxLength={500} rows={2} onChange={(e) => setNote(e.target.value)} />
        </label>
        {again && (
          <Notice tone="warning">
            <span>{again}</span>
            <div className="my-ping-actions">
              <Button onClick={() => send(true)}>Ping again</Button>
              <Button variant="ghost" onClick={() => setAgain(null)}>
                Cancel
              </Button>
            </div>
          </Notice>
        )}
        {off && <Notice tone="error">{off}</Notice>}
        {plainFailure}
        {results?.some((r) => !r.ok) && (
          <ul className="my-ping-results" aria-label="Ping results">
            {results.map((r) => (
              <li key={r.slack_user_id}>
                {r.ok ? (
                  <Badge tone="success">{`${nameOf(r.slack_user_id)}: sent`}</Badge>
                ) : (
                  <Badge tone="danger">{`${nameOf(r.slack_user_id)}: ${r.error ?? "failed"}`}</Badge>
                )}
              </li>
            ))}
          </ul>
        )}
        <div className="my-ping-actions">
          <Button variant="primary" loading={ping.isPending} disabled={ids.length === 0 || again !== null} onClick={() => send(false)}>
            Send ping
          </Button>
          <Button variant="ghost" onClick={onClose}>
            Close
          </Button>
        </div>
      </div>
    </Sheet>
  );
}
