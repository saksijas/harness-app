// 083 F1 fix: a route chunk that fails to load (a deploy removed the old
// hashed files, or the network dropped) says so and offers a reload. Other
// errors are not caught here; they go on to the next boundary.
import { Component, type ReactNode } from "react";

const CHUNK_ERROR = /dynamically imported module|Importing a module script failed|Failed to fetch|Loading chunk|ChunkLoadError/i;
// matched on the error's text; never shown (the page says its own words)
export const isChunkError = (error: unknown) => error instanceof Error && CHUNK_ERROR.test(String(error));

interface Props {
  children: ReactNode;
  /** A new value (the route) clears the error. */
  resetKey?: string;
  /** A piece with no room for a notice (the palette, the key map) shows nothing when its chunk is gone. */
  quiet?: boolean;
}

export class ChunkErrorBoundary extends Component<Props, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError(error: unknown) {
    if (!isChunkError(error)) throw error;
    return { failed: true };
  }

  componentDidUpdate(prev: Props) {
    if (this.state.failed && prev.resetKey !== this.props.resetKey) this.setState({ failed: false });
  }

  render() {
    if (!this.state.failed) return this.props.children;
    if (this.props.quiet) return null;
    return (
      <div role="alert" className="sb-notice" data-tone="warning">
        <p>This page was updated. Reload to get the new version.</p>
        <button type="button" onClick={() => window.location.reload()}>
          Reload
        </button>
      </div>
    );
  }
}
