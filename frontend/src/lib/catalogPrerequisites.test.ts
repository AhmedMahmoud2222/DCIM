import { describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/apiClient";
import { findOrCreateModel, findOrCreateRevision } from "@/lib/catalogPrerequisites";
import type { Page } from "@/types";

interface TestModel {
  id: string;
  manufacturer: string;
  model_name: string;
}

interface TestRevision {
  id: string;
  label: string;
}

function makeModel(index: number): TestModel {
  return {
    id: `model-${index}`,
    manufacturer: `Vendor-${index}`,
    model_name: `Model-${index}`,
  };
}

function makeRevision(index: number): TestRevision {
  return {
    id: `rev-${index}`,
    label: `r${index}`,
  };
}

function makePage<T>(items: T[], total: number, limit = 200, offset = 0): Page<T> {
  return { items, total, limit, offset };
}

describe("findOrCreateModel", () => {
  it("reuses a matching model on page 2 (>200 items) without calling create", async () => {
    const models = Array.from({ length: 205 }, (_, i) => makeModel(i));
    const target = models[202];
    const list = vi.fn(async (limit = 200, offset = 0) =>
      makePage(models.slice(offset, offset + limit), models.length, limit, offset),
    );
    const create = vi.fn(async (manufacturer: string, modelName: string) => ({
      id: "created",
      manufacturer,
      model_name: modelName,
    }));

    const result = await findOrCreateModel(list, create, target.manufacturer, target.model_name);

    expect(result).toBe(target);
    expect(create).not.toHaveBeenCalled();
    expect(list.mock.calls).toEqual([
      [200, 0],
      [200, 200],
    ]);
  });

  it("recovers from ApiError(409) race when the model appears on a later page", async () => {
    const initialModels = Array.from({ length: 205 }, (_, i) => makeModel(i));
    const racedTarget: TestModel = {
      id: "model-raced",
      manufacturer: "Acme",
      model_name: "Switch-X",
    };
    let created = false;
    const list = vi.fn(async (limit = 200, offset = 0) => {
      const source = created ? [...initialModels, racedTarget] : initialModels;
      return makePage(source.slice(offset, offset + limit), source.length, limit, offset);
    });
    const conflict = new ApiError(409, "Conflict", "Model already exists", "req-409");
    const create = vi.fn(async () => {
      created = true;
      throw conflict;
    });

    const result = await findOrCreateModel(list, create, racedTarget.manufacturer, racedTarget.model_name);

    expect(result).toBe(racedTarget);
    expect(create).toHaveBeenCalledTimes(1);
    expect(list.mock.calls).toEqual([
      [200, 0],
      [200, 200],
      [200, 0],
      [200, 200],
    ]);
  });

  it.each([
    ["ApiError(401)", new ApiError(401, "Unauthorized", "Missing token", "req-401")],
    ["ApiError(403)", new ApiError(403, "Forbidden", "Permission denied", "req-403")],
    ["ApiError(422)", new ApiError(422, "Unprocessable Entity", "Invalid payload", "req-422")],
    ["plain Error", new Error("Network failure")],
  ])("does not re-list and rethrows original error on %s", async (_label, error) => {
    const list = vi.fn(async () => makePage<TestModel>([], 0));
    const create = vi.fn(async () => {
      throw error;
    });

    await expect(findOrCreateModel(list, create, "Acme", "Switch-X")).rejects.toBe(error);
    expect(list).toHaveBeenCalledTimes(1);
  });

  it("rethrows original ApiError(409) when recovery list() throws", async () => {
    const conflict = new ApiError(409, "Conflict", "Model already exists", "req-409");
    const list = vi
      .fn<(limit?: number, offset?: number) => Promise<Page<TestModel>>>()
      .mockResolvedValueOnce(makePage<TestModel>([], 0))
      .mockRejectedValueOnce(new Error("Recovery lookup failed"));
    const create = vi.fn(async () => {
      throw conflict;
    });

    await expect(findOrCreateModel(list, create, "Acme", "Switch-X")).rejects.toBe(conflict);
    expect(list).toHaveBeenCalledTimes(2);
  });

  it("rethrows original ApiError(409) when recovery lookup finds no match", async () => {
    const conflict = new ApiError(409, "Conflict", "Model already exists", "req-409");
    const list = vi.fn(async () => makePage<TestModel>([], 0));
    const create = vi.fn(async () => {
      throw conflict;
    });

    await expect(findOrCreateModel(list, create, "Acme", "Switch-X")).rejects.toBe(conflict);
    expect(list).toHaveBeenCalledTimes(2);
  });

  it("terminates cleanly on empty page even when total exceeds offset", async () => {
    const createdModel: TestModel = {
      id: "model-new",
      manufacturer: "Acme",
      model_name: "Switch-X",
    };
    const list = vi.fn(async (limit = 200, offset = 0) => makePage<TestModel>([], 500, limit, offset));
    const create = vi.fn(async () => createdModel);

    const result = await findOrCreateModel(list, create, createdModel.manufacturer, createdModel.model_name);

    expect(result).toBe(createdModel);
    expect(list.mock.calls).toEqual([[200, 0]]);
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("terminates cleanly across server-capped pages smaller than 200", async () => {
    const models = Array.from({ length: 120 }, (_, i) => makeModel(i));
    const createdModel: TestModel = {
      id: "model-new",
      manufacturer: "Acme",
      model_name: "Switch-X",
    };
    const list = vi.fn(async (limit = 200, offset = 0) => {
      const capped = Math.min(limit, 50);
      return makePage(models.slice(offset, offset + capped), models.length, capped, offset);
    });
    const create = vi.fn(async () => createdModel);

    const result = await findOrCreateModel(list, create, createdModel.manufacturer, createdModel.model_name);

    expect(result).toBe(createdModel);
    expect(list.mock.calls).toEqual([
      [200, 0],
      [200, 50],
      [200, 100],
    ]);
    expect(create).toHaveBeenCalledTimes(1);
  });
});

describe("findOrCreateRevision", () => {
  it("reuses a matching revision on page 2 (>200 revisions) without calling create", async () => {
    const revisions = Array.from({ length: 205 }, (_, i) => makeRevision(i));
    const target = revisions[203];
    const list = vi.fn(async (limit: number, offset: number) =>
      makePage(revisions.slice(offset, offset + limit), revisions.length, limit, offset),
    );
    const create = vi.fn(async () => ({ id: "created-rev", label: target.label }));

    const result = await findOrCreateRevision(list, (r) => r.label === target.label, create);

    expect(result).toBe(target);
    expect(create).not.toHaveBeenCalled();
    expect(list.mock.calls).toEqual([
      [200, 0],
      [200, 200],
    ]);
  });

  it("creates a revision when no match exists across all pages", async () => {
    const revisions = Array.from({ length: 205 }, (_, i) => makeRevision(i));
    const createdRevision: TestRevision = { id: "rev-created", label: "r999" };
    const list = vi.fn(async (limit: number, offset: number) =>
      makePage(revisions.slice(offset, offset + limit), revisions.length, limit, offset),
    );
    const create = vi.fn(async () => createdRevision);

    const result = await findOrCreateRevision(list, (r) => r.label === createdRevision.label, create);

    expect(result).toBe(createdRevision);
    expect(create).toHaveBeenCalledTimes(1);
    expect(list.mock.calls).toEqual([
      [200, 0],
      [200, 200],
    ]);
  });
});
