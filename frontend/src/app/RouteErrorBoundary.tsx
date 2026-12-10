import { Component, ErrorInfo, ReactNode } from "react";
import { useLocation } from "react-router-dom";

interface BoundaryProps {
  /** A change of this value clears a caught error, so moving to another page recovers. */
  resetKey: string;
  children: ReactNode;
}

interface BoundaryState {
  error: unknown;
}

class RouteErrorBoundaryInner extends Component<BoundaryProps, BoundaryState> {
  state: BoundaryState = { error: null };

  static getDerivedStateFromError(error: unknown): BoundaryState {
    return { error };
  }

  componentDidUpdate(previous: BoundaryProps) {
    if (this.state.error !== null && previous.resetKey !== this.props.resetKey) {
      this.setState({ error: null });
    }
  }

  componentDidCatch(error: unknown, info: ErrorInfo) {
    console.error("Route failed to render", error, info.componentStack);
  }

  render() {
    if (this.state.error === null) return this.props.children;
    return (
      <div role="alert" className="rounded-sm border border-tone-danger-fg bg-tone-danger-bg p-3 text-sm text-tone-danger-fg">
        <p className="font-medium">This page could not be loaded.</p>
        <p className="mt-1">A newer version of the application may have been deployed. Reload to get the latest version.</p>
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="mt-2 rounded-sm border border-tone-danger-fg px-2 py-1 text-xs font-medium hover:bg-surface-hover"
        >
          Reload
        </button>
      </div>
    );
  }
}

/** Catches a page that fails to render, such as a route chunk whose download was rejected after a
 * deploy, inside the app shell so the sidebar and header stay usable. Navigating clears the error. */
export function RouteErrorBoundary({ children }: { children: ReactNode }) {
  const location = useLocation();
  return <RouteErrorBoundaryInner resetKey={location.pathname}>{children}</RouteErrorBoundaryInner>;
}
