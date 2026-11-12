import type { ReactNode } from "react";

/** Small inline SVG icons (stroke = currentColor, decorative: aria-hidden).
 * No icon dependency. The button or tile that holds one carries the name. */
function Icon({ children, size = 20 }: { children: ReactNode; size?: number }) {
  return (
    <svg
      className="icon"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {children}
    </svg>
  );
}

export const ArrowUpIcon = () => (
  <Icon>
    <path d="M12 19V5M5 12l7-7 7 7" />
  </Icon>
);

export const ArrowDownIcon = () => (
  <Icon>
    <path d="M12 5v14M5 12l7 7 7-7" />
  </Icon>
);

export const ShieldIcon = ({ size }: { size?: number }) => (
  <Icon size={size}>
    <path d="M12 3l8 3v6c0 4.5-3.2 7.8-8 9-4.8-1.2-8-4.5-8-9V6z" />
    <path d="M9 12l2 2 4-4" />
  </Icon>
);

export const CopyIcon = ({ size = 16 }: { size?: number }) => (
  <Icon size={size}>
    <rect x="9" y="9" width="11" height="11" rx="2" />
    <path d="M5 15V6a2 2 0 0 1 2-2h9" />
  </Icon>
);

export const HelpCircleIcon = ({ size = 16 }: { size?: number }) => (
  <Icon size={size}>
    <circle cx="12" cy="12" r="9" />
    <path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 .9-1 1.7M12 17h.01" />
  </Icon>
);

export const SearchIcon = ({ size = 18 }: { size?: number }) => (
  <Icon size={size}>
    <circle cx="11" cy="11" r="7" />
    <path d="M20 20l-3.5-3.5" />
  </Icon>
);

export const ChevronDownIcon = ({ size = 16 }: { size?: number }) => (
  <Icon size={size}>
    <path d="M6 9l6 6 6-6" />
  </Icon>
);

export const FileIcon = ({ size = 16 }: { size?: number }) => (
  <Icon size={size}>
    <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" />
    <path d="M14 3v5h5" />
  </Icon>
);

// attachments Task 5: the composer's "Attach files" button
export const PaperclipIcon = ({ size = 20 }: { size?: number }) => (
  <Icon size={size}>
    <path d="M21 11.5l-8.6 8.6a5 5 0 0 1-7.1-7.1l8.6-8.6a3.3 3.3 0 0 1 4.7 4.7l-8.6 8.6a1.7 1.7 0 0 1-2.4-2.4l7.9-7.9" />
  </Icon>
);
// end attachments Task 5

export const AlertIcon = ({ size = 16 }: { size?: number }) => (
  <Icon size={size}>
    <path d="M12 3l10 18H2z" />
    <path d="M12 10v5M12 18.5v.01" />
  </Icon>
);

export const RefreshIcon = ({ size = 14 }: { size?: number }) => (
  <Icon size={size}>
    <path d="M20 11a8 8 0 0 0-14-4.5L4 9M4 4v5h5" />
    <path d="M4 13a8 8 0 0 0 14 4.5L20 15M20 20v-5h-5" />
  </Icon>
);

// repolish Task 2: the status icons, looked up by name (StatusRing).
export type IconName =
  | "dots" | "spinner" | "hand" | "moon" | "alert" | "eye" | "check" | "clock" | "pause"
  | "chat" | "inbox" | "agents" | "settings" // repolish Task 4
  | "chevron" | "say" | "read" | "search" | "edit" | "run" | "web" | "helper" | "play" | "question" | "plan" | "dot" | "tool" // repolish Task 10
  | "x" // P2e Task 3
  | "info" | "copy" | "pr" | "merged" | "back" // P2e Task 4
  | "feed" | "issues" | "worktree" | "more" // Pair Task 25
  | "workspace" // workspace Task 5
  | "lightbulb" // nav reorganize: Jam
  | "plus"; // 086 T4: the phone's New tab

export function NamedIcon({ name, size = 14 }: { name: IconName; size?: number }) {
  switch (name) {
    case "dots":
      return (
        <Icon size={size}>
          <path d="M6 12h.01M12 12h.01M18 12h.01" />
        </Icon>
      );
    case "spinner":
      return (
        <Icon size={size}>
          <path d="M12 3a9 9 0 0 1 9 9" />
        </Icon>
      );
    case "hand":
      return (
        <Icon size={size}>
          <path d="M8 13V6a1.5 1.5 0 0 1 3 0v5M11 11V4.5a1.5 1.5 0 0 1 3 0V11M14 11V6a1.5 1.5 0 0 1 3 0v8a7 7 0 0 1-7 7h-1a6 6 0 0 1-5-3l-2-4a1.5 1.5 0 0 1 2.5-1.5L8 15" />
        </Icon>
      );
    case "moon":
      return (
        <Icon size={size}>
          <path d="M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z" />
        </Icon>
      );
    // Pair Task 25
    case "feed":
      return (
        <Icon size={size}>
          <path d="M4 6h16M4 12h16M4 18h10" />
        </Icon>
      );
    case "issues":
      return (
        <Icon size={size}>
          <circle cx="12" cy="12" r="9" />
          <path d="M12 8v5M12 16h.01" />
        </Icon>
      );
    case "worktree":
      return (
        <Icon size={size}>
          <circle cx="6" cy="6" r="2" />
          <circle cx="6" cy="18" r="2" />
          <circle cx="18" cy="9" r="2" />
          <path d="M6 8v8M18 11c0 4-6 3-12 5" />
        </Icon>
      );
    case "more":
      return (
        <Icon size={size}>
          <path d="M5 12h.01M12 12h.01M19 12h.01" />
        </Icon>
      );
    // end Pair Task 25
    // nav reorganize: Jam's lightbulb
    /* 086 T4 */
    case "plus":
      return (
        <Icon size={size}>
          <path d="M12 5v14M5 12h14" />
        </Icon>
      );
    /* end 086 T4 */
    case "lightbulb":
      return (
        <Icon size={size}>
          <path d="M9 18h6M10 21h4" />
          <path d="M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z" />
        </Icon>
      );
    // workspace Task 5: a tree pane beside a wide one
    case "workspace":
      return (
        <Icon size={size}>
          <rect x="3" y="4" width="18" height="16" rx="2" />
          <path d="M9 4v16M5 8h2M5 12h2M5 16h2" />
        </Icon>
      );
    // end workspace Task 5
    case "alert":
      return <AlertIcon size={size} />;
    case "eye":
      return (
        <Icon size={size}>
          <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" />
          <circle cx="12" cy="12" r="3" />
        </Icon>
      );
    case "check":
      return (
        <Icon size={size}>
          <path d="M5 12.5l4.5 4.5L19 7" />
        </Icon>
      );
    case "clock":
      return (
        <Icon size={size}>
          <circle cx="12" cy="12" r="9" />
          <path d="M12 7v5l3 2" />
        </Icon>
      );
    case "pause":
      return (
        <Icon size={size}>
          <path d="M9 6v12M15 6v12" />
        </Icon>
      );
    // P2e Task 3: failed and cancelled
    case "x":
      return (
        <Icon size={size}>
          <path d="M7 7l10 10M17 7L7 17" />
        </Icon>
      );
    // end P2e Task 3
    // repolish Task 4: the four tab icons
    case "chat":
      return (
        <Icon size={size}>
          <path d="M4 5h16v11H9l-5 4z" />
        </Icon>
      );
    case "inbox":
      return (
        <Icon size={size}>
          <path d="M3 13l3-8h12l3 8v6H3zM3 13h5a4 4 0 0 0 8 0h5" />
        </Icon>
      );
    case "agents":
      return (
        <Icon size={size}>
          <circle cx="9" cy="8" r="3" />
          <path d="M3 20a6 6 0 0 1 12 0M16 5a3 3 0 0 1 0 6M18 20a6 6 0 0 0-3-5" />
        </Icon>
      );
    case "settings":
      return (
        <Icon size={size}>
          <path d="M4 7h10M18 7h2M4 17h2M10 17h10" />
          <circle cx="16" cy="7" r="2" />
          <circle cx="8" cy="17" r="2" />
        </Icon>
      );
    // end repolish Task 4
    // repolish Task 10
    case "chevron":
      return (
        <Icon size={size}>
          <path d="M9 6l6 6-6 6" />
        </Icon>
      );
    case "say":
      return (
        <Icon size={size}>
          <path d="M4 5h16v11H9l-5 4z" />
        </Icon>
      );
    case "read":
      return (
        <Icon size={size}>
          <path d="M6 3h9l4 4v14H6zM14 3v5h5" />
        </Icon>
      );
    case "search":
      return (
        <Icon size={size}>
          <circle cx="11" cy="11" r="6" /><path d="M20 20l-4.5-4.5" />
        </Icon>
      );
    case "edit":
      return (
        <Icon size={size}>
          <path d="M4 20l4-1 11-11-3-3L5 16z" />
        </Icon>
      );
    case "run":
      return (
        <Icon size={size}>
          <path d="M5 7l5 5-5 5M12 18h7" />
        </Icon>
      );
    case "web":
      return (
        <Icon size={size}>
          <circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18" />
        </Icon>
      );
    case "helper":
      return (
        <Icon size={size}>
          <circle cx="9" cy="8" r="3" /><path d="M3 20a6 6 0 0 1 12 0M17 11a3 3 0 1 0 0-6M21 20a5 5 0 0 0-4-5" />
        </Icon>
      );
    case "play":
      return (
        <Icon size={size}>
          <path d="M8 5l11 7-11 7z" />
        </Icon>
      );
    case "question":
      return (
        <Icon size={size}>
          <circle cx="12" cy="12" r="9" /><path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 .9-1 1.7M12 17h.01" />
        </Icon>
      );
    case "plan":
      return (
        <Icon size={size}>
          <path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01" />
        </Icon>
      );
    case "dot":
      return (
        <Icon size={size}>
          <circle cx="12" cy="12" r="2" />
        </Icon>
      );
    case "tool":
      return (
        <Icon size={size}>
          <path d="M14.5 6a4 4 0 0 0-4.5 5L4 17l3 3 6-6a4 4 0 0 0 5-4.5l-2.5 2.5-2.5-.5-.5-2.5z" />
        </Icon>
      );
    // end repolish Task 10
    // P2e Task 4: the task page's details button, copy, the PR row glyphs, back
    case "info":
      return (
        <Icon size={size}>
          <circle cx="12" cy="12" r="9" />
          <path d="M12 11v5M12 8h.01" />
        </Icon>
      );
    case "copy":
      return (
        <Icon size={size}>
          <rect x="9" y="9" width="11" height="11" rx="2" />
          <path d="M5 15V5a1 1 0 0 1 1-1h10" />
        </Icon>
      );
    case "pr":
      return (
        <Icon size={size}>
          <circle cx="6" cy="6" r="2" />
          <circle cx="6" cy="18" r="2" />
          <circle cx="18" cy="18" r="2" />
          <path d="M6 8v8M18 16V9a3 3 0 0 0-3-3h-4M13 4l-2 2 2 2" />
        </Icon>
      );
    case "merged":
      return (
        <Icon size={size}>
          <circle cx="6" cy="6" r="2" />
          <circle cx="6" cy="18" r="2" />
          <circle cx="18" cy="12" r="2" />
          <path d="M6 8v8M6 8a6 6 0 0 0 6 4h4" />
        </Icon>
      );
    case "back":
      return (
        <Icon size={size}>
          <path d="M15 6l-6 6 6 6" />
        </Icon>
      );
    // end P2e Task 4
  }
}
// end repolish Task 2
