// attachments Task 5: files in the chat composer (paperclip, paste, drop).
import { ApiError } from "../api/client";
import type { components } from "../api/schema";

export type AttachmentOut = components["schemas"]["AttachmentOut"];

/** The server's limits (core/attachments.py); the client refuses first. */
export const MAX_BYTES = 20 * 1024 * 1024;
export const MAX_PER_MESSAGE = 10;
/** The server's own words for the same refusals. */
export const TOO_BIG = "A file can be at most 20 MB.";
export const TOO_MANY = `A message can carry at most ${MAX_PER_MESSAGE} files.`;

/** One file in the composer: uploading as soon as it is added. */
export interface Attached {
  key: string;
  file: File;
  name: string;
  size: number;
  /** An object URL for an image's thumbnail (revoked on remove or send). */
  preview?: string;
  state: "uploading" | "ready" | "failed";
  /** The staged attachment's id once uploaded. */
  id?: string;
  error?: string;
}

/** POST the raw file (never multipart); the stored attachment. */
export async function uploadAttachment(file: Blob, name: string): Promise<AttachmentOut> {
  const response = await globalThis.fetch(
    `${window.location.origin}/api/attachments?name=${encodeURIComponent(name)}`,
    {
      method: "POST",
      body: file,
      credentials: "same-origin",
      headers: { "Content-Type": file.type || "application/octet-stream" },
    },
  );
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = body && typeof body === "object" && "detail" in body ? (body as { detail: unknown }).detail : body;
    throw new ApiError(response.status, detail);
  }
  return body as AttachmentOut;
}

/** Forget a staged upload; a file already sent or gone is not an error. */
export async function deleteAttachment(id: string): Promise<void> {
  await globalThis
    .fetch(`${window.location.origin}/api/attachments/${encodeURIComponent(id)}`, {
      method: "DELETE",
      credentials: "same-origin",
    })
    .catch(() => undefined);
}

const pad = (n: number) => String(n).padStart(2, "0");

/** `pasted-YYYYMMDD-HHMMSS.png`: a pasted image arrives as "image.png". */
export function pastedName(type: string, now: Date): string {
  const ext = (type.split("/")[1] ?? "png").replace("jpeg", "jpg").replace(/[^a-z0-9]/gi, "") || "png";
  const day = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}`;
  const time = `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `pasted-${day}-${time}.${ext}`;
}

/** The files a paste carries (text pastes carry none). An unnamed pasted
 * image is renamed `pasted-…`. */
export function filesFromClipboard(data: DataTransfer | null, now = new Date()): File[] {
  if (!data) return [];
  const files = Array.from(data.files ?? []);
  return files.map((f) => {
    const unnamed = !f.name || /^image\.\w+$/i.test(f.name);
    if (!f.type.startsWith("image/") || !unnamed) return f;
    return new File([f], pastedName(f.type, now), { type: f.type, lastModified: f.lastModified });
  });
}

/** The files a drop carries (dragged text or links carry none). */
export function filesFromDrop(data: DataTransfer | null): File[] {
  return data ? Array.from(data.files ?? []) : [];
}

/** Whether a drag carries files (so the composer shows its drop zone). */
export const dragHasFiles = (data: DataTransfer | null) => !!data && Array.from(data.types ?? []).includes("Files");

/** `512 B`, `120 KB`, `3.4 MB`, as the server writes sizes. */
export function humanSize(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${Math.ceil(size / 1024)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

/** Why `incoming` cannot join `current` files: the first refusal, or null. */
export function refusal(current: number, incoming: File[]): string | null {
  if (incoming.some((f) => f.size > MAX_BYTES)) return TOO_BIG;
  if (current + incoming.length > MAX_PER_MESSAGE) return TOO_MANY;
  return null;
}
