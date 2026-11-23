// 083 F1/T1: the New task form's fields, apart from the page so the shell can hold a draft
import type { Mode } from "./modes";

export interface NewTaskDraft {
  title: string;
  repo: string;
  body: string;
  mode: Mode | null; // null: the ?mode= link, else Deliver (P2e Task 5)
  personaId: string;
  draftId?: string; // repolish Task 24: an orchestrator draft this task replaces
  pr?: string; // PR form: the existing PR a Deliver task continues; undefined: the first PR link in the text
}

export const EMPTY_DRAFT: NewTaskDraft = { title: "", repo: "", body: "", mode: null, personaId: "" };
