// repolish Task 6: New task is an action, not a place.
import {
  createContext,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
  Suspense, // 083 F1/T1
  lazy, // 083 F1/T1
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useLocation, useNavigate } from "react-router";
const NewTask = lazy(() => import("../pages/NewTask").then((m) => ({ default: m.NewTask }))); // 083 F1/T1
import { Drawer } from "vaul";
import type { Mode } from "../lib/modes"; // repolish Task 24
import { EMPTY_DRAFT, type NewTaskDraft } from "../lib/newTaskDraft"; // 083 F1/T1
import { ChunkErrorBoundary } from "./ChunkErrorBoundary"; // 083 fix wave I2
import { RouteFallback } from "./RouteFallback"; // 083 F1/T1
import { useIsDesktop } from "./AppShell";

/** `open()` keeps the half-written task; `open(prefill)` replaces it (Task 24:
 * a task-draft card's Edit passes the draft's fields and its id). */
export interface NewTaskPrefill {
  title?: string;
  body?: string;
  repo?: string;
  mode?: Mode; // repolish Task 24
  personaId?: string; // repolish Task 24
  draftId?: string; // repolish Task 24: the draft this edit replaces
}
export interface NewTaskApi {
  open: (prefill?: NewTaskPrefill) => void;
}
const Ctx = createContext<NewTaskApi>({ open: () => {} });
export const useNewTask = (): NewTaskApi => useContext(Ctx);

export function NewTaskSheet({
  open,
  onOpenChange,
  draft,
  setDraft,
  onDone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  draft: NewTaskDraft;
  setDraft: Dispatch<SetStateAction<NewTaskDraft>>;
  onDone: (taskId: string) => void;
}) {
  const desktop = useIsDesktop();
  return (
    <Drawer.Root
      open={open}
      onOpenChange={onOpenChange}
      direction={desktop ? "right" : "bottom"}
      // repolish Task 6 follow-up: no snap points; the phone sheet opens full height and stays still
    >
      <Drawer.Portal>
        <Drawer.Overlay className="sheet-overlay" />
        <Drawer.Content
          className={desktop ? "new-sheet sheet-right" : "new-sheet sheet-bottom"}
          aria-describedby={undefined}
        >
          <Drawer.Title className="sheet-title">New task</Drawer.Title>
          <div className="sheet-body">
            <ChunkErrorBoundary>
              <Suspense fallback={<RouteFallback />}>
                <NewTask draft={draft} setDraft={setDraft} onDone={onDone} />
              </Suspense>
            </ChunkErrorBoundary>
          </div>
        </Drawer.Content>
      </Drawer.Portal>
    </Drawer.Root>
  );
}

/** Provided by AppShell. `/tasks/new` opens the sheet over Home (P2e Task 5); closing it
 * there goes back to `/`. The draft lives here, so closing keeps it. */
export function NewTaskProvider({ children }: { children: ReactNode }) {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const onRoute = pathname === "/tasks/new";
  const [opened, setOpened] = useState(false);
  const [draft, setDraft] = useState<NewTaskDraft>(EMPTY_DRAFT);
  const open = onRoute || opened;
  useEffect(() => {
    if (onRoute) setOpened(true);
  }, [onRoute]);
  const change = useCallback(
    (next: boolean) => {
      setOpened(next);
      // repolish Task 24: dismissing an edit spends it; a later save cancels nothing.
      if (!next) setDraft((d) => (d.draftId ? { ...d, draftId: undefined } : d));
      if (!next && onRoute) void navigate("/", { replace: true });
    },
    [onRoute, navigate],
  );
  // repolish fix m4b-m5: a form in the sheet that navigates by itself (Review
  // stack -> the review page, From Linear -> the task) must not leave the
  // sheet open over the page it went to. Leaving the page the sheet was
  // opened on closes it. The draft stays, as when the sheet is dismissed.
  const last = useRef(pathname);
  useEffect(() => {
    if (last.current === pathname) return;
    last.current = pathname;
    if (pathname !== "/tasks/new") {
      setOpened(false);
      // repolish final fix (B-M1): a close by leaving spends the edit, as a dismiss does
      setDraft((d) => (d.draftId ? { ...d, draftId: undefined } : d));
      // end repolish final fix
    }
  }, [pathname]);
  // end repolish fix m4b-m5
  // repolish Task 24: open(prefill) replaces the draft with the prefill.
  const api = useMemo<NewTaskApi>(
    () => ({
      open: (prefill) => {
        if (prefill) setDraft({ ...EMPTY_DRAFT, ...prefill });
        setOpened(true);
      },
    }),
    [],
  );
  // end repolish Task 24
  return (
    <Ctx.Provider value={api}>
      {children}
      <NewTaskSheet
        open={open}
        onOpenChange={change}
        draft={draft}
        setDraft={setDraft}
        onDone={(id) => {
          // the request resolved: now the sheet may go, and the draft with it
          setOpened(false);
          setDraft(EMPTY_DRAFT);
          void navigate(`/tasks/${id}`);
        }}
      />
    </Ctx.Provider>
  );
}
// end repolish Task 6
