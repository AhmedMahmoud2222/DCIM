import { describe, expect, it } from "vitest";

import type { ImportJob } from "@/types";
import { IMPORT_JOBS_POLL_MS, importJobsRefetchInterval } from "./importJobPolling";

const job = (id: string, status: string): ImportJob => ({
  id,
  floor_plan_id: "fp",
  status,
  original_filename: `${id}.dxf`,
  file_size_bytes: 1,
  rejection_reason: null,
  created_at: "2026-01-01T00:00:00Z",
});

describe("importJobsRefetchInterval", () => {
  it("polls while any job is queued or parsing", () => {
    expect(importJobsRefetchInterval([job("a", "parsed"), job("b", "queued")], "a")).toBe(IMPORT_JOBS_POLL_MS);
    expect(importJobsRefetchInterval([job("a", "parsing")], null)).toBe(IMPORT_JOBS_POLL_MS);
  });

  it("polls while the selected job is not yet in the list", () => {
    expect(importJobsRefetchInterval([job("a", "parsed")], "new")).toBe(IMPORT_JOBS_POLL_MS);
    expect(importJobsRefetchInterval(undefined, "new")).toBe(IMPORT_JOBS_POLL_MS);
  });

  it("stops once every job is terminal", () => {
    expect(importJobsRefetchInterval([job("a", "parsed"), job("b", "failed"), job("c", "rejected")], "a")).toBe(false);
  });

  it("does not poll with no jobs and nothing selected", () => {
    expect(importJobsRefetchInterval([], null)).toBe(false);
    expect(importJobsRefetchInterval(undefined, null)).toBe(false);
  });
});
