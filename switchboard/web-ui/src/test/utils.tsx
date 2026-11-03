import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, vi } from "vitest";
import type { ApiEvent } from "../api/types";
import { LiveEventsProvider } from "../live/LiveEvents";

export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export interface Call {
  method: string;
  path: string;
  body: unknown;
}

type RouteHandler = (body: unknown, url: URL) => Response | Promise<Response>;

/** Stub fetch with "METHOD /path" handlers (query strings ignored); every
 * request is recorded. Unknown routes answer 404. */
export function mockApi(routes: Record<string, RouteHandler>): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", async (request: Request) => {
    const url = new URL(request.url);
    const text = request.method === "GET" ? "" : await request.text();
    const body: unknown = text ? JSON.parse(text) : undefined;
    calls.push({ method: request.method, path: url.pathname + url.search, body });
    const handler = routes[`${request.method} ${url.pathname}`];
    return handler ? handler(body, url) : json({ detail: "not found" }, 404);
  });
  return calls;
}

/** A controllable EventSource (jsdom has none). */
export class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static instances: FakeEventSource[] = [];

  readonly url: string;
  readyState = FakeEventSource.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  private listeners = new Map<string, ((event: Event) => void)[]>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close(): void {
    this.readyState = FakeEventSource.CLOSED;
  }

  open(): void {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.(new Event("open"));
  }

  emit(event: ApiEvent): void {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(event) }));
  }

  dispatch(type: string, data?: string): void {
    // Pair Task 17: `data` (the hello frame's stream id)
    for (const listener of this.listeners.get(type) ?? []) listener(new MessageEvent(type, { data }));
  }

  fail(closed: boolean): void {
    this.readyState = closed ? FakeEventSource.CLOSED : FakeEventSource.CONNECTING;
    this.onerror?.(new Event("error"));
  }
}

afterEach(() => {
  FakeEventSource.instances = [];
});

export function latestSource(): FakeEventSource {
  const source = FakeEventSource.instances.at(-1);
  if (!source) throw new Error("no EventSource was opened");
  return source;
}

function Where() {
  const location = useLocation();
  return (
    <>
      <div data-testid="location">{location.pathname}</div>
      <div data-testid="search" hidden>{location.search}</div> {/* repolish Task 4 */}
      <div data-testid="hash" hidden>{location.hash}</div> {/* P2e Task 5 */}
    </>
  );
}

/** Render `ui` at `path` (matched by `route`) with query client, live
 * events (a FakeEventSource) and a router that reports navigations. */
export function renderPage(
  ui: ReactElement,
  { path = "/", route = "/" }: { path?: string; route?: string } = {},
) {
  vi.stubGlobal("EventSource", FakeEventSource);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={client}>
      <LiveEventsProvider flushMs={0} retryMs={10}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path={route} element={ui} />
            <Route path="*" element={<p>elsewhere</p>} />
          </Routes>
          <Where />
        </MemoryRouter>
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
  return { client, ...result };
}

// repolish Task 4: render the whole app at a route with a fixture overview.
import { overview as overviewFixture } from "./fixtures";
import type { Overview } from "../api/types";
import type { InboxItem } from "../api/types"; // repolish Task 15
import { home as homeFixture } from "./fixtures"; // P2e Task 5
import type { Home, TaskRowData } from "../api/types"; // P2e Task 5
import { board as boardFixture } from "./fixtures"; // Pair Task 17
import type { Card } from "../api/types"; // Pair Task 17

/** Stub `window.matchMedia`: every query answers `matches`. */
export function mockMatchMedia(matches: boolean): void {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

/** Render `ui` (the App) at `route`; `router.location` reads the live location. */
export function renderApp(
  ui: ReactElement,
  // repolish Task 15: `inboxItems` (a list, or a getter read per request)
  // answers GET /api/inbox/items; `routes` add or replace handlers.
  {
    route = "/",
    overview = {},
    inboxItems = [],
    routes = {},
    home = {}, // P2e Task 5
    taskRows = [], // P2e Task 5
    boardCards = [], // Pair Task 17
  }: {
    route?: string;
    overview?: Partial<Overview>;
    inboxItems?: InboxItem[] | (() => InboxItem[]);
    routes?: Record<string, RouteHandler>;
    /** P2e Task 5: GET /api/home; its inbox lists come from `inboxItems`. */
    home?: Partial<Home>;
    taskRows?: TaskRowData[];
    /** Pair Task 17: GET /api/board's cards (Idle listed when ?idle=true). */
    boardCards?: Card[];
  } = {},
) {
  const items = () => (typeof inboxItems === "function" ? inboxItems() : inboxItems);
  const calls = mockApi({
    "GET /api/overview": () => json(overviewFixture(overview)),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/inbox/items": () =>
      json({ items: items(), needs_you: items().filter((i) => i.section === "needs_you").length }),
    // P2e Task 5
    "GET /api/home": () => json(homeFixture(home, items())),
    "GET /api/task-list": () =>
      json({ rows: taskRows, done_count: taskRows.filter((r) => r.section === "done").length }),
    // end P2e Task 5
    // Pair Task 17
    "GET /api/board": (_body, url) => json(boardFixture(boardCards, url.searchParams.get("idle") === "true")),
    // end Pair Task 17
    "GET /api/agents": () => json({ agents: [], short: [] }), // 048 Task 5
    ...routes,
  });
  // end repolish Task 15
  const rendered = renderPage(ui, { path: route, route: "/*" });
  const router = {
    get location() {
      return {
        pathname: rendered.getByTestId("location").textContent ?? "",
        search: rendered.getByTestId("search").textContent ?? "",
        hash: rendered.getByTestId("hash").textContent ?? "", // P2e Task 5
      };
    },
  };
  return { ...rendered, router, calls }; // repolish Task 15: calls
}
// end repolish Task 4
