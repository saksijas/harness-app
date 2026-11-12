import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import { App } from "./App";
import { AppErrorBoundary } from "./components/AppErrorBoundary"; // 083 fix wave I2
import { watchLook } from "./lib/look"; // 048 Task 7
import { LiveEventsProvider } from "./live/LiveEvents";
import "@fontsource-variable/inter"; // 083 T1
import "./styles/index.css";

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

watchLook(); // 048 Task 7: data-look follows the choice and the width

createRoot(document.getElementById("root") as HTMLElement).render(
  <StrictMode>
    <AppErrorBoundary>
      <QueryClientProvider client={client}>
        <LiveEventsProvider>
          <BrowserRouter basename="/app">
            <App />
          </BrowserRouter>
        </LiveEventsProvider>
      </QueryClientProvider>
    </AppErrorBoundary>
  </StrictMode>,
);
