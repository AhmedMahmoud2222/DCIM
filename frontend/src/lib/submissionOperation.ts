import type { MutableRefObject } from "react";

import { newIdempotencyKey } from "@/lib/idempotencyKey";

/** One logical create submission: an idempotency key bound to the exact payload it was
 * generated for, plus any server-side prerequisites (e.g. model/revision ids) already
 * created for it. An unchanged retry reuses all of it; any edit starts a new operation. */
export interface SubmissionOperation<S extends object> {
  fingerprint: string;
  key: string;
  state: Partial<S>;
}

export type SubmissionOperationRef<S extends object> = MutableRefObject<SubmissionOperation<S> | null>;

/** Return the current operation when `fingerprint` is unchanged, else start a new one.
 * The key is generated before the caller makes any API call, so a
 * `SecureRandomUnavailableError` leaves zero requests sent (and the ref untouched). */
export function resolveSubmissionOperation<S extends object>(
  ref: SubmissionOperationRef<S>,
  fingerprint: string,
): SubmissionOperation<S> {
  if (ref.current !== null && ref.current.fingerprint === fingerprint) return ref.current;
  const operation: SubmissionOperation<S> = { fingerprint, key: newIdempotencyKey(), state: {} };
  ref.current = operation;
  return operation;
}
