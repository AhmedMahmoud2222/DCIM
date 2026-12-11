import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { lazy, Suspense } from "react";
import { Link, MemoryRouter, Outlet, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RouteErrorBoundary } from "./RouteErrorBoundary";

// A page whose chunk download fails, as when a deploy removed the hashed asset an open tab asks for.
const MissingChunkPage = lazy(() => Promise.reject(new TypeError("Failed to fetch dynamically imported module")));

function Shell() {
  return (
    <div>
      <nav aria-label="Main">
        <Link to="/broken">Broken</Link>
        <Link to="/working">Working</Link>
      </nav>
      <main>
        <RouteErrorBoundary>
          <Suspense fallback={<div role="status">Loading…</div>}>
            <Outlet />
          </Suspense>
        </RouteErrorBoundary>
      </main>
    </div>
  );
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route element={<Shell />}>
          <Route path="/broken" element={<MissingChunkPage />} />
          <Route path="/working" element={<h1>Working page</h1>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe("RouteErrorBoundary", () => {
  const reload = vi.fn();
  const originalLocation = window.location;
  const silenceWindowError = (event: ErrorEvent) => event.preventDefault();

  beforeEach(() => {
    // React (and jsdom) report the caught error on the console; keep the test output clean.
    vi.spyOn(console, "error").mockImplementation(() => {});
    window.addEventListener("error", silenceWindowError);
    Object.defineProperty(window, "location", { configurable: true, value: { ...originalLocation, reload } });
  });

  afterEach(() => {
    window.removeEventListener("error", silenceWindowError);
    Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
    reload.mockReset();
    vi.restoreAllMocks();
  });

  it("shows a recovery message inside the shell when a route chunk import rejects", async () => {
    renderAt("/broken");

    expect(await screen.findByRole("alert")).toHaveTextContent("This page could not be loaded.");
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Working" })).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
  });

  it("reloads the page when Reload is clicked", async () => {
    const user = userEvent.setup();
    renderAt("/broken");

    await user.click(await screen.findByRole("button", { name: "Reload" }));

    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("clears the error when the user navigates to another page", async () => {
    const user = userEvent.setup();
    renderAt("/broken");
    await screen.findByRole("alert");

    await user.click(screen.getByRole("link", { name: "Working" }));

    expect(await screen.findByRole("heading", { name: "Working page" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
