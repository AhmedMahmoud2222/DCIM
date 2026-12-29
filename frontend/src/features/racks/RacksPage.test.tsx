import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as api from "@/features/racks/api";
import * as managedAssetApi from "@/features/managed-assets/api";
import { RacksPage } from "@/features/racks/RacksPage";
import { ADMINISTRATOR_TEST_USER, renderWithProviders, VIEWER_TEST_USER } from "@/test/renderWithProviders";
import { ApiError } from "@/lib/apiClient";
import { CurrentUser } from "@/lib/authStore";
import { Page, Rack, Room } from "@/types";

vi.mock("@/features/racks/api");
vi.mock("@/features/managed-assets/api");

// RacksPage.tsx's "New Rack" toggle is gated only by an authenticated session (any
// permission), so exercising the "Bulk Import" gate needs its own users carrying/lacking
// rack:import specifically, rather than reusing ADMINISTRATOR_TEST_USER/VIEWER_TEST_USER
// as-is (catalog-designer permissions, per src/test/renderWithProviders.tsx).
const RACK_IMPORTER_USER: CurrentUser = { ...ADMINISTRATOR_TEST_USER, permission_codes: ["rack:read", "rack:import"] };
const RACK_VIEWER_USER: CurrentUser = { ...VIEWER_TEST_USER, permission_codes: ["rack:read"] };

function mockPage<T>(items: T[]): Page<T> {
  return { items, total: items.length, limit: 200, offset: 0 };
}

describe("RacksPage bulk-import gating", () => {
  beforeEach(() => {
    vi.mocked(api.listRacks).mockResolvedValue(mockPage<Rack>([]));
    vi.mocked(api.listRooms).mockResolvedValue(mockPage<Room>([]));
  });

  it("shows the Bulk Import button for a user with rack:import", async () => {
    renderWithProviders(<RacksPage />, { user: RACK_IMPORTER_USER });

    expect(await screen.findByRole("button", { name: "Bulk Import" })).toBeInTheDocument();
  });

  it("hides the Bulk Import button for a user without rack:import", async () => {
    renderWithProviders(<RacksPage />, { user: RACK_VIEWER_USER });

    await screen.findByRole("heading", { name: "Racks" });
    expect(screen.queryByRole("button", { name: "Bulk Import" })).not.toBeInTheDocument();
  });
});

describe("RacksPage lifecycle feedback", () => {
  const manager: CurrentUser = {
    ...ADMINISTRATOR_TEST_USER,
    permission_codes: ["rack:read", "managed_asset:update_lifecycle"],
  };

  it("shows and focuses a page-level notice after a rack row installs", async () => {
    const rack: Rack = {
      id: "rack-planned", asset_tag: "RACK-01", lifecycle_status: "planned", model_revision_id: "rev-1",
      name: "Rack 01", owner: null, notes: null, version: 1, created_at: "2026-01-01T00:00:00Z", placement: null,
    };
    vi.mocked(api.listRacks).mockResolvedValue(mockPage([rack]));
    vi.mocked(managedAssetApi.transitionManagedAssetLifecycle).mockResolvedValue({
      id: rack.id, asset_type: "rack", asset_tag: rack.asset_tag, serial_number: null, lifecycle_status: "installed",
      created_at: rack.created_at,
    });
    const user = userEvent.setup();
    renderWithProviders(<RacksPage />, { user: manager });

    await user.click(await screen.findByRole("button", { name: "Mark installed: Rack 01" }));
    await user.click(screen.getByRole("button", { name: "Confirm install Rack 01" }));
    const notice = await screen.findByRole("status", { name: "" });
    expect(notice).toHaveTextContent("Rack 01 installation status saved.");
    expect(notice).toHaveFocus();
  });
});

describe("RacksPage Idempotency-Key (issue #338)", () => {
  const KEY_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  const creator: CurrentUser = { ...ADMINISTRATOR_TEST_USER, permission_codes: ["rack:read", "rack:create"] };
  const created: Rack = {
    id: "rack-new", asset_tag: "RACK-9", lifecycle_status: "planned", model_revision_id: "rev-1",
    name: "Rack 9", owner: null, notes: null, version: 1, created_at: "2026-01-01T00:00:00Z", placement: null,
  };


  // Constraint-aware fake catalog: mirrors UNIQUE(manufacturer, model_name) on rack_model.
  // Rows persist across attempts within a test, like the real database.
  type FakeModel = { id: string; manufacturer: string; model_name: string; created_at: string };
  type FakeRevision = {
    id: string;
    rack_model_id: string;
    height_u: number;
    width_mm: number;
    depth_mm: number;
    weight_capacity_kg: number | null;
  };
  let models: FakeModel[] = [];
  let revisions: FakeRevision[] = [];
  function installFakeCatalog() {
    models = [];
    revisions = [];
    vi.mocked(api.listRackModels).mockImplementation(async () => mockPage(models) as never);
    vi.mocked(api.listRackModelRevisions).mockImplementation(async (id: string, limit = 200, offset = 0) => {
      const matching = revisions.filter((r) => r.rack_model_id === id);
      return { items: matching.slice(offset, offset + limit), total: matching.length, limit, offset } as never;
    });
    vi.mocked(api.createRackModel).mockImplementation(async (manufacturer: string, model_name: string) => {
      if (models.some((m) => m.manufacturer === manufacturer && m.model_name === model_name)) {
        throw new ApiError(409, "Conflict", "The request conflicts with an existing resource or constraint.", null);
      }
      const m = { id: `model-${models.length + 1}`, manufacturer, model_name, created_at: "" };
      models.push(m);
      return m as never;
    });
    vi.mocked(api.createRackModelRevision).mockImplementation(async (rack_model_id: string, body) => {
      const r = { id: `rev-${revisions.length + 1}`, rack_model_id, weight_capacity_kg: null, ...body };
      revisions.push(r);
      return r as never;
    });
  }

  beforeEach(() => {
    vi.mocked(api.listRacks).mockResolvedValue(mockPage<Rack>([]));
    vi.mocked(api.listRooms).mockResolvedValue(mockPage<Room>([]));
    installFakeCatalog();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  async function submit(user: ReturnType<typeof userEvent.setup>) {
    if (!screen.queryByPlaceholderText("Display name")) {
      await user.click(await screen.findByRole("button", { name: "New Rack" }));
    }
    for (const [placeholder, value] of [
      ["Asset tag (e.g. RACK-A01)", "RACK-9"],
      ["Display name", "Rack 9"],
      ["Manufacturer", "Acme"],
      ["Model name", "R1"],
    ]) {
      await user.clear(screen.getByPlaceholderText(placeholder));
      await user.type(screen.getByPlaceholderText(placeholder), value);
    }
    await user.click(screen.getByRole("button", { name: "Create Rack" }));
  }

  it("reuses the key across a retry and rotates it after success", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack)
      .mockRejectedValueOnce(new Error("Temporary failure."))
      .mockResolvedValueOnce(created)
      .mockResolvedValueOnce(created);
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await screen.findByText("Temporary failure.");
    await user.click(screen.getByRole("button", { name: "Create Rack" }));
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(2));
    const calls = vi.mocked(api.createRack).mock.calls;
    expect(calls[1][1]).toBe(calls[0][1]);

    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(3));
    expect(vi.mocked(api.createRack).mock.calls[2][1]).not.toBe(calls[0][1]);
  });

  it("falls back to getRandomValues when crypto.randomUUID is missing", async () => {
    const user = userEvent.setup();
    const realGetRandomValues = globalThis.crypto.getRandomValues.bind(globalThis.crypto);
    vi.stubGlobal("crypto", { getRandomValues: realGetRandomValues });
    vi.mocked(api.createRack).mockResolvedValue(created);
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.createRack).mock.calls[0][1]).toMatch(KEY_PATTERN);
  });

  it("shows the actionable message and makes zero API calls without secure randomness", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("crypto", {});
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    expect(await screen.findByText(/cannot generate a secure request key/i)).toBeInTheDocument();
    expect(api.createRackModel).not.toHaveBeenCalled();
    expect(api.createRackModelRevision).not.toHaveBeenCalled();
    expect(api.createRack).not.toHaveBeenCalled();
  });

  it("retries an unchanged submission without recreating the model or revision", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack)
      .mockRejectedValueOnce(new Error("Temporary failure."))
      .mockResolvedValueOnce(created);
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await screen.findByText("Temporary failure.");
    await user.click(screen.getByRole("button", { name: "Create Rack" }));
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(2));
    expect(api.createRackModel).toHaveBeenCalledTimes(1);
    expect(api.createRackModelRevision).toHaveBeenCalledTimes(1);
    const calls = vi.mocked(api.createRack).mock.calls;
    expect(calls[1][0].model_revision_id).toBe("rev-1");
    expect(calls[1][1]).toBe(calls[0][1]);
  });

  it("rotates the key but reuses the existing model and revision after a rack-name edit", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockRejectedValueOnce(new Error("Temporary failure.")).mockResolvedValueOnce(created);
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await screen.findByText("Temporary failure.");
    await user.type(screen.getByPlaceholderText("Display name"), "-B");
    await user.click(screen.getByRole("button", { name: "Create Rack" }));
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(2));
    const calls = vi.mocked(api.createRack).mock.calls;
    expect(calls[1][1]).not.toBe(calls[0][1]);
    expect(calls[1][0].model_revision_id).toBe(calls[0][0].model_revision_id);
    expect(models).toHaveLength(1);
    expect(revisions).toHaveLength(1);
  });

  it("creates a new revision (same model) when only the dimensions are edited", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockRejectedValueOnce(new Error("Temporary failure.")).mockResolvedValueOnce(created);
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await screen.findByText("Temporary failure.");
    await user.clear(screen.getByLabelText("Height (U)"));
    await user.type(screen.getByLabelText("Height (U)"), "24");
    await user.click(screen.getByRole("button", { name: "Create Rack" }));
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(2));
    expect(models).toHaveLength(1);
    expect(revisions.map((r) => r.height_u)).toEqual([42, 24]);
    const calls = vi.mocked(api.createRack).mock.calls;
    expect(calls[1][1]).not.toBe(calls[0][1]);
    expect(calls[1][0].model_revision_id).toBe("rev-2");
  });

  it("rotates the key but reuses existing prerequisites after cancel and reopen", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockRejectedValueOnce(new Error("Temporary failure.")).mockResolvedValueOnce(created);
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await screen.findByText("Temporary failure.");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(2));
    const calls = vi.mocked(api.createRack).mock.calls;
    expect(calls[1][1]).not.toBe(calls[0][1]);
    expect(calls[1][0].model_revision_id).toBe(calls[0][0].model_revision_id);
    expect(models).toHaveLength(1);
    expect(revisions).toHaveLength(1);
  });

  it("recovers from a create race by re-resolving the model that now exists", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockResolvedValue(created);
    vi.mocked(api.listRackModels)
      .mockResolvedValueOnce(mockPage<never>([]) as never)
      .mockImplementation(async () => mockPage(models) as never);
    models.push({ id: "model-x", manufacturer: "Acme", model_name: "R1", created_at: "" });
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(1));
    expect(models).toHaveLength(1);
    expect(revisions[0].rack_model_id).toBe("model-x");
  });

  // Paginated, constraint-aware listing: honors limit/offset like the backend list handler.
  function installPagedModelList() {
    vi.mocked(api.listRackModels).mockImplementation(async (limit = 200, offset = 0) => (
      { items: models.slice(offset, offset + limit), total: models.length, limit, offset }
    ) as never);
  }
  function seedModels(count: number, targetIndex: number) {
    for (let i = 0; i < count; i++) {
      const target = i === targetIndex;
      models.push({
        id: target ? "model-target" : `filler-${i}`,
        manufacturer: target ? "Acme" : "Filler",
        model_name: target ? "R1" : `F${i}`,
        created_at: "",
      });
    }
  }

  it("reuses a model that lives beyond the first catalog page instead of creating a duplicate", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockRejectedValueOnce(new Error("Temporary failure.")).mockResolvedValueOnce(created);
    seedModels(201, 200);
    installPagedModelList();
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await screen.findByText("Temporary failure.");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(2));
    expect(api.createRackModel).not.toHaveBeenCalled();
    expect(models).toHaveLength(201);
    expect(revisions).toHaveLength(1);
    expect(revisions.every((r) => r.rack_model_id === "model-target")).toBe(true);
    const calls = vi.mocked(api.createRack).mock.calls;
    expect(calls[1][1]).not.toBe(calls[0][1]);
  });

  it("re-resolves across pages after a create conflict on a model beyond the first page", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockResolvedValue(created);
    seedModels(201, 200);
    const hidden = models.pop()!; // concurrent creator inserts it after our first lookup
    installPagedModelList();
    vi.mocked(api.createRackModel).mockImplementation(async () => {
      models.push(hidden);
      throw new ApiError(409, "Conflict", "The request conflicts with an existing resource or constraint.", null);
    });
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(1));
    expect(api.createRackModel).toHaveBeenCalledTimes(1);
    expect(revisions[0].rack_model_id).toBe("model-target");
  });

  it("does not reuse a revision with matching dimensions when weight_capacity_kg is non-null", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockResolvedValue(created);
    models.push({ id: "model-1", manufacturer: "Acme", model_name: "R1", created_at: "" });
    revisions.push({
      id: "rev-weighted",
      rack_model_id: "model-1",
      height_u: 42,
      width_mm: 600,
      depth_mm: 1000,
      weight_capacity_kg: 1000,
    });
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(1));
    expect(api.createRackModel).not.toHaveBeenCalled();
    expect(api.createRackModelRevision).toHaveBeenCalledTimes(1);
    expect(revisions).toHaveLength(2);
    expect(revisions[1].weight_capacity_kg).toBeNull();
    expect(vi.mocked(api.createRack).mock.calls[0][0].model_revision_id).toBe("rev-2");
  });

  it("reuses a matching revision that lives beyond the first revision page", async () => {
    const user = userEvent.setup();
    vi.mocked(api.createRack).mockResolvedValue(created);
    models.push({ id: "model-target", manufacturer: "Acme", model_name: "R1", created_at: "" });
    for (let i = 0; i < 201; i++) {
      const target = i === 200;
      revisions.push({
        id: target ? "rev-target" : `rev-filler-${i}`,
        rack_model_id: "model-target",
        height_u: target ? 42 : 24,
        width_mm: 600,
        depth_mm: 1000,
        weight_capacity_kg: null,
      });
    }
    renderWithProviders(<RacksPage />, { user: creator });

    await submit(user);
    await waitFor(() => expect(api.createRack).toHaveBeenCalledTimes(1));
    expect(api.createRackModel).not.toHaveBeenCalled();
    expect(api.createRackModelRevision).not.toHaveBeenCalled();
    expect(api.listRackModelRevisions).toHaveBeenCalledWith("model-target", 200, 200);
    expect(revisions).toHaveLength(201);
    expect(vi.mocked(api.createRack).mock.calls[0][0].model_revision_id).toBe("rev-target");
  });
});
