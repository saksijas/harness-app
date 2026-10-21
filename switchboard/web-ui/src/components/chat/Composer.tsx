import { type Dispatch, type SetStateAction, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowUpIcon, FileIcon, PaperclipIcon } from "../icons";
import { useNewTask } from "../NewTaskSheet"; // repolish Task 6
// attachments Task 5
import {
  type Attached,
  MAX_BYTES,
  MAX_PER_MESSAGE,
  TOO_BIG,
  TOO_MANY,
  deleteAttachment,
  dragHasFiles,
  filesFromClipboard,
  filesFromDrop,
  humanSize,
  uploadAttachment,
} from "../../lib/attachments";
import { plainError } from "../../lib/plainError";
// end attachments Task 5

/** The docked composer. It grows with the text up to six lines (the CSS caps
 * the height), then scrolls inside itself. Enter sends; Shift+Enter is a new
 * line; an IME composing (for example Japanese input) uses Enter to confirm,
 * never to send.
 *
 * attachments Task 5: files come from the paperclip (any type), a paste
 * (Cmd/Ctrl+V of an image; a text paste stays text) or a drop. Each uploads
 * the moment it is added and shows as a chip (thumbnail or file icon, name,
 * size, state, remove). A file over 20 MB or an 11th file is refused here,
 * before any upload. Send waits for every upload to finish. */
export function Composer({
  value,
  onChange,
  onSend,
  off,
  files: lifted,
  onFilesChange,
}: {
  value: string;
  onChange: (value: string) => void;
  onSend: () => void;
  off: boolean;
  /** attachments Task 5: the page keeps the files (it sends them). */
  files?: Attached[];
  onFilesChange?: Dispatch<SetStateAction<Attached[]>>;
}) {
  const newTask = useNewTask(); // repolish Task 6
  const box = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || !el.scrollHeight) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [value]);
  // attachments Task 5
  const [own, setOwn] = useState<Attached[]>([]);
  const files = lifted ?? own;
  const setFiles = onFilesChange ?? setOwn;
  const picker = useRef<HTMLInputElement>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const seq = useRef(0);
  const live = useRef(new Set<string>()); // chips on screen (a removed one's upload is deleted)
  useEffect(() => {
    live.current = new Set(files.map((f) => f.key));
  }, [files]);
  const patch = (key: string, change: Partial<Attached>) =>
    setFiles((cur) => cur.map((f) => (f.key === key ? { ...f, ...change } : f)));
  const upload = (item: Attached) => {
    uploadAttachment(item.file, item.name).then(
      (out) => {
        if (!live.current.has(item.key)) return void deleteAttachment(out.id);
        patch(item.key, { state: "ready", id: out.id, error: undefined });
      },
      (error: unknown) => patch(item.key, { state: "failed", error: plainError(error) }),
    );
  };
  const add = (incoming: File[]) => {
    if (!incoming.length || off) return;
    const fits = incoming.filter((f) => f.size <= MAX_BYTES);
    const room = Math.max(0, MAX_PER_MESSAGE - files.length);
    const taken = fits.slice(0, room);
    setNotice(fits.length < incoming.length ? TOO_BIG : taken.length < fits.length ? TOO_MANY : null);
    if (!taken.length) return;
    const added: Attached[] = taken.map((file) => {
      seq.current += 1;
      return {
        key: `f${seq.current}`,
        file,
        name: file.name || "file",
        size: file.size,
        preview:
          file.type.startsWith("image/") && typeof URL.createObjectURL === "function"
            ? URL.createObjectURL(file)
            : undefined,
        state: "uploading",
      };
    });
    for (const a of added) live.current.add(a.key);
    setFiles((cur) => [...cur, ...added]);
    added.forEach(upload);
  };
  const remove = (item: Attached) => {
    if (item.preview) URL.revokeObjectURL?.(item.preview);
    live.current.delete(item.key);
    if (item.id) void deleteAttachment(item.id);
    setFiles((cur) => cur.filter((f) => f.key !== item.key));
    setNotice(null);
  };
  const retry = (item: Attached) => {
    patch(item.key, { state: "uploading", error: undefined });
    upload({ ...item, state: "uploading" });
  };
  const uploading = files.some((f) => f.state === "uploading");
  const ready = files.some((f) => f.state === "ready");
  const canSend = !off && !uploading && (!!value.trim() || ready);
  // end attachments Task 5
  return (
    <form
      className="composer"
      data-dragging={dragging ? "true" : undefined}
      onSubmit={(event) => {
        event.preventDefault();
        if (canSend) onSend();
      }}
      // attachments Task 5: drop files anywhere on the composer
      onDragOver={(event) => {
        if (off || !dragHasFiles(event.dataTransfer)) return;
        event.preventDefault();
        setDragging(true);
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false);
      }}
      onDrop={(event) => {
        if (!dragHasFiles(event.dataTransfer)) return;
        event.preventDefault();
        setDragging(false);
        add(filesFromDrop(event.dataTransfer));
      }}
    >
      {/* attachments Task 5 */}
      {(files.length > 0 || notice) && (
        <div className="composer-tray">
          {notice && (
            <p className="composer-notice" role="alert">
              {notice}
            </p>
          )}
          {files.length > 0 && (
            <ul className="composer-chips" aria-label="Attached files">
              {files.map((f) => (
                <li key={f.key} className="file-chip" data-state={f.state}>
                  {f.preview ? <img className="file-chip-thumb" src={f.preview} alt="" /> : <FileIcon size={18} />}
                  <span className="file-chip-text">
                    <span className="file-chip-name" title={f.name}>
                      {f.name}
                    </span>
                    <span className="file-chip-meta">
                      {humanSize(f.size)}
                      {f.state === "uploading" && " · Uploading…"}
                      {f.state === "failed" && " · Not uploaded"}
                    </span>
                  </span>
                  {f.state === "failed" && (
                    <button type="button" className="file-chip-retry" onClick={() => retry(f)} title={f.error}>
                      Retry
                    </button>
                  )}
                  <button type="button" className="file-chip-remove" aria-label={`Remove ${f.name}`} onClick={() => remove(f)}>
                    ×
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {/* end attachments Task 5 */}
      {/* repolish Task 6 */}
      <button type="button" className="composer-plus" aria-label="New task" onClick={() => newTask.open()}> {/* repolish Task 24: open takes a prefill */}
        +
      </button>
      {/* end repolish Task 6 */}
      {/* attachments Task 5: any file type (no accept filter) */}
      <button
        type="button"
        className="composer-attach"
        aria-label="Attach files"
        title="Attach files"
        disabled={off}
        onClick={() => picker.current?.click()}
      >
        <PaperclipIcon />
      </button>
      <input
        ref={picker}
        type="file"
        multiple
        hidden
        aria-label="Choose files to attach"
        onChange={(event) => {
          add(Array.from(event.target.files ?? []));
          event.target.value = "";
        }}
      />
      {/* end attachments Task 5 */}
      {/* CLI Chat Task 5 */}<span className="composer-prompt" aria-hidden="true">❯</span>{/* end CLI Chat Task 5 */}
      <textarea
        ref={box}
        aria-label="Message to the orchestrator"
        placeholder="Message the orchestrator…"
        rows={1}
        maxLength={32000}
        value={value}
        disabled={off}
        onChange={(event) => onChange(event.target.value)}
        onPaste={(event) => {
          // attachments Task 5: pasted files attach; a text paste stays text
          const pasted = filesFromClipboard(event.clipboardData);
          if (!pasted.length) return;
          event.preventDefault();
          add(pasted);
        }}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.shiftKey) return;
          if (event.nativeEvent.isComposing || event.keyCode === 229) return;
          event.preventDefault();
          if (canSend) onSend(); // attachments Task 5: never while uploading
        }}
      />
      <button type="submit" className="send" data-state={canSend ? "ready" : "idle"} aria-label="Send" disabled={!canSend}>
        <ArrowUpIcon />
      </button>
    </form>
  );
}
