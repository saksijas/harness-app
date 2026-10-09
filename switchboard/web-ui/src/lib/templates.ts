// repolish Task 24: three static templates (spec §15.4, R15). No server storage.
export const TEMPLATES = [
  { label: "Bug fix", title: "Fix: ", body: "What happens:\nWhat should happen:\nHow to reproduce:" },
  { label: "Docs sync", title: "Docs: ", body: "Which docs:\nWhat changed in the code:" },
  { label: "Dependency bump", title: "Bump ", body: "Package:\nFrom → to:\nWhy:" },
] as const;
// end repolish Task 24
