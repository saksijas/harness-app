/*
 * 053: a run whose page is legacy (old events, no transcript rows) still
 * shows a message sent to it now.
 *
 * Ways it can fail, written before the fix:
 * 1. no stream is opened for a legacy run, so the new row never arrives;
 * 2. the stream asks for rows after the legacy page's last event id, past
 *    the run's first rows (seq 1);
 * 3. the new row is added to the legacy entries instead of the page being
 *    read again as the run's own rows.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { FakeEventSource, json, mockApi } from "../../test/utils";
import { useTranscript } from "./useTranscript";

const row = (seq: number, kind: string, body: string) => ({
  seq, at: "2026-11-03T10:00:00+00:00", kind, source: kind === "user" ? "operator" : null, tool: null,
  tool_id: null, is_error: null, body, body_bytes: body.length, preview: false, body_url: null,
});

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
});
afterEach(() => vi.unstubAllGlobals());

test("a legacy run streams from its first row, then reads its page again", async () => {
  let pages = 0;
  mockApi({
    "GET /api/runs/r_1/transcript": () => {
      pages += 1;
      return pages === 1
        ? json({ entries: [row(4071, "assistant", "Waiting for the next step.")], next_before: null, legacy: true })
        : json({ entries: [row(1, "user", "Double tap")], next_before: null, legacy: false });
    },
  });
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useTranscript("r_1"), { wrapper });
  await waitFor(() => expect(result.current.log?.legacy).toBe(true));
  // 1, 2. a stream, from the run's own first row
  await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
  expect(FakeEventSource.instances[0]!.url).toBe("/api/runs/r_1/transcript/stream?after=0");
  // 3. the first row reads the page again: the run's rows, not legacy
  act(() => {
    FakeEventSource.instances[0]!.onmessage?.(new MessageEvent("message", { data: JSON.stringify(row(1, "user", "Double tap")) }));
  });
  await waitFor(() => expect(result.current.log?.legacy).toBe(false));
  expect(result.current.log?.entries.map((e) => e.body)).toEqual(["Double tap"]);
  expect(pages).toBe(2);
});
