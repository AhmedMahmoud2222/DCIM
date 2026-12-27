import { ApiError } from "@/lib/apiClient";
import type { Page } from "@/types";

interface NamedModel {
  id: string;
  manufacturer: string;
  model_name: string;
}

const CATALOG_PAGE_SIZE = 200;

async function findInPages<T>(
  list: (limit: number, offset: number) => Promise<Page<T>>,
  matches: (item: T) => boolean,
): Promise<T | undefined> {
  // Walk every page: the matching item may sit beyond the first page.
  let offset = 0;
  for (;;) {
    const page = await list(CATALOG_PAGE_SIZE, offset);
    const hit = page.items.find(matches);
    if (hit) return hit;
    offset += page.items.length;
    if (page.items.length === 0 || offset >= page.total) return undefined;
  }
}

/** Resolve a catalog model for (manufacturer, model_name), reusing an existing row.
 * The backend enforces UNIQUE(manufacturer, model_name), so blindly POSTing would fail
 * for any model that already exists (including one created by an earlier partial
 * attempt). If the create fails with a 409 conflict (e.g. a concurrent creator won the
 * race), look the model up once more before giving up with the original error. */
export async function findOrCreateModel<M extends NamedModel>(
  list: (limit?: number, offset?: number) => Promise<Page<M>>,
  create: (manufacturer: string, modelName: string) => Promise<M>,
  manufacturer: string,
  modelName: string,
): Promise<M> {
  const match = () =>
    findInPages(list, (m) => m.manufacturer === manufacturer && m.model_name === modelName);
  const existing = await match();
  if (existing) return existing;
  try {
    return await create(manufacturer, modelName);
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 409) throw error;
    try {
      const raced = await match();
      if (raced) return raced;
    } catch {
      // Preserve the original 409 conflict if the recovery lookup itself fails.
      throw error;
    }
    throw error;
  }
}

/** Reuse an existing (immutable) revision with the wanted spec, else create one. */
export async function findOrCreateRevision<R extends { id: string }>(
  list: (limit: number, offset: number) => Promise<Page<R>>,
  matches: (revision: R) => boolean,
  create: () => Promise<R>,
): Promise<R> {
  return (await findInPages(list, matches)) ?? create();
}
