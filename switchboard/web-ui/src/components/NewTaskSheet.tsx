// repolish Task 6: New task is an action, not a place.
import {
  createContext,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { useLocation, useNavigate } from "react-router";
import { Drawer } from "vaul";
import { EMPTY_DRAFT, NewTask, type NewTaskDraft } from "../pages/NewTask";
import { useIsDesktop } from "./AppShell";

/** Task 24 extends `open` with a prefill; callers always go through `open()`. */
export interface NewTaskApi {
  open: () => void;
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
            <NewTask draft={draft} setDraft={setDraft} onDone={onDone} />
          </div>
        </Drawer.Content>
      </Drawer.Portal>
    </Drawer.Root>
  );
}

/** Provided by AppShell. `/tasks/new` opens the sheet over the chat; closing it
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
      if (!next && onRoute) void navigate("/", { replace: true });
    },
    [onRoute, navigate],
  );
  const api = useMemo<NewTaskApi>(() => ({ open: () => setOpened(true) }), []);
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
