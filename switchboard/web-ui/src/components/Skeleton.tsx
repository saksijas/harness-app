// P2e Task 2 (U8): placeholders with the content's shape, so the page does not jump
// when data lands. One busy region each, with a hidden label for screen readers.

function Busy({ className, children, label = "Loading" }: { className: string; children?: React.ReactNode; label?: string }) {
  return (
    <div className={className} role="status" aria-busy="true" aria-label={label}>
      {children}
    </div>
  );
}

/** One block; give it a width and height with `className` or `style`. */
export function Skeleton({ className = "", label }: { className?: string; label?: string }) {
  // a span, so it can sit inside a paragraph
  return <span className={`skeleton ${className}`.trim()} role="status" aria-busy="true" aria-label={label ?? "Loading"} />;
}

/** A list of rows: a round lead, a title line and a shorter second line. */
export function ListSkeleton({ rows = 3, label }: { rows?: number; label?: string }) {
  return (
    <Busy className="skeleton-list" label={label}>
      {Array.from({ length: rows }, (_, i) => (
        <div className="skeleton-row" data-skeleton-row key={i}>
          <span className="skeleton skeleton-dot" />
          <span className="skeleton-lines">
            <span className="skeleton skeleton-line" />
            <span className="skeleton skeleton-line short" />
          </span>
        </div>
      ))}
    </Busy>
  );
}

/** A card or a whole page body: a heading line and three text lines. */
export function CardSkeleton({ label }: { label?: string }) {
  return (
    <Busy className="skeleton-card" label={label}>
      <span className="skeleton skeleton-title" />
      <span className="skeleton skeleton-line" />
      <span className="skeleton skeleton-line" />
      <span className="skeleton skeleton-line short" />
    </Busy>
  );
}
