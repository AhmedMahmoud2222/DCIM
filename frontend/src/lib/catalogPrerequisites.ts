import type { Page } from "@/types";

interface NamedModel {
  id: string;
  manufacturer: string;
  model_name: string;
}

/** Resolve a catalog model for (manufacturer, model_name), reusing an existing row.
 * The backend enforces UNIQUE(manufacturer, model_name), so blindly POSTing would fail
 * for any model that already exists (including one created by an earlier partial
 * attempt). If the create still fails (e.g. a concurrent creator won the race), look
 * the model up once more before giving up with the original error. */
export async function findOrCreateModel<M extends NamedModel>(
  list: () => Promise<Page<M>>,
  create: (manufacturer: string, modelName: string) => Promise<M>,
  manufacturer: string,
  modelName: string,
): Promise<M> {
  const match = (page: Page<M>) =>
    page.items.find((m) => m.manufacturer === manufacturer && m.model_name === modelName);
  const existing = match(await list());
  if (existing) return existing;
  try {
    return await create(manufacturer, modelName);
  } catch (error) {
    const raced = match(await list());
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
