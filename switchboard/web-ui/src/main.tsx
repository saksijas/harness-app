import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import { App } from "./App";
import { LiveEventsProvider } from "./live/LiveEvents";
import "./styles.css";

const client = new QueryClient({
  defaultOptions: {
    queries: {
      // Live events invalidate what changed; no polling, no refetch storms.
      staleTime: 30_000,
      refetchOnWindowFocus: true,
      retry: (count, error) => count < 2 && !("status" in error && error.status === 404),
    },
  },
});

createRoot(document.getElementById("root") as HTMLElement).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <LiveEventsProvider>
        <BrowserRouter basename="/app">
          <App />
        </BrowserRouter>
      </LiveEventsProvider>
    </QueryClientProvider>
  </StrictMode>,
);
