import type { Page } from "@/types";

interface NamedModel {
  id: string;
  manufacturer: string;
  model_name: string;
}

const MODEL_PAGE_SIZE = 200;

/** Resolve a catalog model for (manufacturer, model_name), reusing an existing row.
 * The backend enforces UNIQUE(manufacturer, model_name), so blindly POSTing would fail
 * for any model that already exists (including one created by an earlier partial
 * attempt). If the create still fails (e.g. a concurrent creator won the race), look
 * the model up once more before giving up with the original error. */
export async function findOrCreateModel<M extends NamedModel>(
  list: (limit?: number, offset?: number) => Promise<Page<M>>,
  create: (manufacturer: string, modelName: string) => Promise<M>,
  manufacturer: string,
  modelName: string,
): Promise<M> {
  const match = async (): Promise<M | undefined> => {
    // Walk every page: the matching model may sit beyond the first page.
    let offset = 0;
    for (;;) {
      const page = await list(MODEL_PAGE_SIZE, offset);
      const hit = page.items.find((m) => m.manufacturer === manufacturer && m.model_name === modelName);
      if (hit) return hit;
      offset += page.items.length;
      if (page.items.length === 0 || offset >= page.total) return undefined;
    }
  };
  const existing = await match();
  if (existing) return existing;
  try {
    return await create(manufacturer, modelName);
  } catch (error) {
    const raced = await match();
    if (raced) return raced;
    throw error;
  }
}

/** Reuse an existing (immutable) revision with the wanted spec, else create one. */
export async function findOrCreateRevision<R extends { id: string }>(
  list: () => Promise<Page<R>>,
  matches: (revision: R) => boolean,
  create: () => Promise<R>,
): Promise<R> {
  return (await list()).items.find(matches) ?? create();
}
