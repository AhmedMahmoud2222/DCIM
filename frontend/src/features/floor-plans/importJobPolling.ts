import type { ImportJob } from "@/types";

/** Job statuses the background import worker can still move on from (see backend floorplan_import task). */
const IN_FLIGHT_STATUSES = new Set(["queued", "parsing"]);

export const IMPORT_JOBS_POLL_MS = 3000;

/**
 * Poll the import-job list only while it can still change on its own: a job is queued or parsing, or the selected job
 * (e.g. one just uploaded) is not in the list yet. Once every job is terminal, polling stops.
 */
export function importJobsRefetchInterval(jobs: ImportJob[] | undefined, selectedJobId: string | null): number | false {
  if (selectedJobId && !(jobs ?? []).some((j) => j.id === selectedJobId)) return IMPORT_JOBS_POLL_MS;
  return (jobs ?? []).some((j) => IN_FLIGHT_STATUSES.has(j.status)) ? IMPORT_JOBS_POLL_MS : false;
}
