# Celery task delivery and recovery matrix

**Status:** documentation only, Revision 02, part of [ADR-0014](ADR-0014-celery-redis-operational-envelope.md). Source baseline `main@49f88a0e769f8e34894fc395d9bcb03abf29eddd`. No test was run, no container started and no environment inspected while writing this matrix.

**Labels:** SOURCE VERIFIED (a mechanism read in the cited file; it does not show behavior under a real fault), TEST REFERENCE FOUND (a test file or helper naming the task or scenario was located by search; assertions not inspected, nothing run; no execution or pass is implied), TEST EVIDENCED (specific inspected test assertions exercise the stated behavior; no row carries this label in this revision), UNVERIFIED (includes every end-to-end recovery outcome until controlled fault testing), UNKNOWN, NOT APPLICABLE. Where a cell has no label, the whole cell is SOURCE VERIFIED. Nothing here promises exactly-once delivery. Every task can run more than once and can be lost; the columns say what limits that exposure.

## Inventory reconciliation

- **Authoritative inventory located.** RFC v2 section 2.5 lists 24 Celery tasks at `df6e3bd1`, and RFC v2.1 section 6.2 keeps that membership unchanged with an evidence boundary: names, queues, intervals and the early-ack default are verified source facts; crash, Redis-loss and duplicate-delivery recovery are hypotheses unless a named test evidences them. This matrix follows that boundary.
- **Membership check.** All 24 RFC task names equal the 24 names registered in source at `df6e3bd1` and at `49f88a0e` (checked by grep at both commits, task names identical). No task was added, removed or renamed between the RFC baseline and current main.
- **Historical task reconciliation.** The #195 RFC audit baseline `4a9980bd22dc058850d3106dd329cb208076d37a` has 23 `@celery_app.task` declarations. The accepted baseline `df6e3bd1f5ee919a5fa7332158b1f93eb7943f8a` has 24, and the reviewed implementation baseline `49f88a0e769f8e34894fc395d9bcb03abf29eddd` has 24. Comparing registered names at the three commits shows one addition between the audit baseline and the accepted baseline: `app.infrastructure.tasks.maintenance.purge_expired_idempotency_keys` (Python function `purge_expired_idempotency_keys_task`), introduced by commit `81b41467` (DB-03, #372). Codex identified the same task independently. No name was removed or renamed. The task is default-disabled: it is a strict no-op while `idempotency_purge_enabled` is false, and enabling it stays under hold #374.
- **Beat split.** 14 tasks run on a beat schedule and 10 are dispatched on demand (14 + 10 = 24). No `@shared_task` declaration exists and no task is registered outside `backend/app/infrastructure/tasks/`.
- Names below carry the prefix `app.infrastructure.tasks.` (omitted for width). Line numbers are the decorator lines at the baseline.

### Crosswalk to the RFC v2 numbering

| RFC # | This matrix # | RFC # | This matrix # | RFC # | This matrix # |
|---|---|---|---|---|---|
| 1 | 3 | 9 | 10 | 17 | 20 |
| 2 | 11 | 10 | 23 | 18 | 21 |
| 3 | 12 | 11 | 24 | 19 | 22 |
| 4 | 13 | 12 | 4 | 20 | 1 |
| 5 | 14 | 13 | 5 | 21 | 2 |
| 6 | 15 | 14 | 6 | 22 | 16 |
| 7 | 8 | 15 | 7 | 23 | 17 |
| 8 | 9 | 16 | 19 | 24 | 18 |

### Differences between the RFC rows and source

| Item | RFC v2 statement | Source at `49f88a0e` | Resolution |
|---|---|---|---|
| Bulk-import parse, enqueue failure (RFC 2, matrix 11) | API returns 502 and "job stays uploaded" | `dispatch_parse_job_or_fail` sets status `failed_parse` with a rejection reason, then returns 502 (`api/v1/bulk_import.py`) | Source governs. The matrix says `failed_parse`. |
| Floor-plan import, lost message (RFC 7 to 9, matrix 8 to 10) | "job stuck in parsing" | A message that never reaches a worker leaves the job `queued`. `parsing` is reached only after `_start` runs, so only a worker killed after `_start` leaves `parsing`. | Both states are listed. Neither has a sweeper. |
| Bulk-import commit, enqueue failure (RFC 3, matrix 12) | 502, job stays `validated` | The API resets `committing` to `validated` and returns 502 (`bulk_import.py`, lines after 236) | Matches. Evidence upgraded to SOURCE VERIFIED. |
| Catalog extraction attempt cap (RFC 5, matrix 14) | `catalog_extraction_max_attempts` default 3 | `config.py:173` default 3; lease default 300 s (`:172`) | Matches. |
| Outbox (RFC 20, 21, matrix 1, 2) | `processing` committed before the `.delay()` loop; 5 min reclaim; `bind=True`, `max_retries=5`, no `self.retry()` | Same (`outbox_dispatcher.py`) | Matches. |
| ITSM and notification duplicate window (RFC 10, 16) | Medium risk for external side effects after a crash before the DB commit | Not exercised by any test run here. RFC v2.1 classes it a hypothesis. `test_itsm_servicenow.py` exists; its coverage of this window was not read. | Kept as hypothesis. UNVERIFIED. |
| Recovery owner for 8 to 10 and 11 (RFC 2, 7 to 9) | Caller or Operator | No sweeper found in source | Matches. |

## Recovery qualification

Every recovery or redispatch statement in this matrix describes a **source-confirmed mechanism** and an **expected** result. Recovery through a sweeper is expected only if the durable row exists and is eligible, beat is running, Redis is available to accept the dispatch, a worker is available, and the claim succeeds. A test reference found for a task does not prove end-to-end recovery. Actual recovery outcomes are UNVERIFIED until controlled fault testing, which this documentation pass did not perform.

## Recovery ownership for all 24 tasks

Owner terms follow RFC v2: **Auto (Beat)** means a scheduled sweeper or tick is the expected recovery mechanism; **Caller / Operator** means no automatic mechanism was found and a person must resubmit or intervene. Both describe expected mechanisms, not verified outcomes.

| Recovery owner | Tasks (matrix numbers) | Note |
|---|---|---|
| Auto (Beat), self-scheduled | 1, 3, 4, 5, 6, 13, 15, 16, 18, 20, 21, 22, 24 | The next scheduled tick is the recovery path. Task 7 is the exception below. |
| Auto (Beat), through a sweeper task | 2 (via 1, 5 minute reclaim), 12 (via 13), 14 (via 15), 17 (via 18), 19 (via 20), 23 (via 24) | Sweeper re-dispatches eligible rows. |
| Auto (Beat) after enablement only | 7 | Strict no-op by default; enabling is held under #374. |
| Caller / Operator | 8, 9, 10, 11 | No sweeper found. The user resubmits. Task 11 also marks the job `failed_parse` if the API cannot dispatch. |
| Auto (Beat) plus Operator | 2 (rows in `failed`), 19 and 23 (external side effects, reconciliation at the provider), 3 (DBA if a partition is overdue) | The Operator part is a manual step outside the application. |

Each of the 24 numbers appears at least once above (1 to 24).

## Global facts that apply to every row

| ID | Fact | Label |
|---|---|---|
| G1 | Broker and result backend are both `settings.redis_url` (`celery_app.py:14`). | SOURCE VERIFIED |
| G2 | The application sets no `acks_late`, `task_reject_on_worker_lost`, `visibility_timeout`, `task_time_limit`, `task_soft_time_limit`, `autoretry_for`, `retry_backoff`, `result_expires` or `task_ignore_result`. Only `process_outbox_event` declares `max_retries` and it never calls `self.retry`. | SOURCE VERIFIED |
| G3 | With G2, Celery defaults apply: acknowledgement happens before the task body runs, no hard or soft time limit, no automatic retry. The defaults themselves are Celery documented behavior for the pinned build, not exercised here. | UNVERIFIED |
| G4 | Retry in this codebase is database driven: a row holds `attempts`, `next_attempt_at` and a status, and a sweeper re-dispatches due rows. | SOURCE VERIFIED |
| G5 | One worker service consumes `default,maintenance,extraction,reports,notifications`. Worker concurrency is not set. Production adds prefetch 1 and 100 tasks per child. | SOURCE VERIFIED (flags), UNKNOWN (concurrency in a deployed container) |
| G6 | One beat service, interval schedules, schedule file at `/tmp/celerybeat-schedule`. Replay of ticks missed during an outage is not asserted. | SOURCE VERIFIED (config), UNVERIFIED (replay) |
| G7 | Redis persistence settings are not set in either Compose file. Message survival across a Redis restart is not asserted. | SOURCE VERIFIED (absence), UNKNOWN (outcome) |
| G8 | Task return values go to the Redis result backend. No application code reads them back (grep for `AsyncResult` and `.get(timeout` found nothing). Job status comes from PostgreSQL rows. | SOURCE VERIFIED |

## A. Identity, trigger, queue, retries

| # | Registered name (module:line) | Trigger or schedule | Queue / worker | Retries and limits |
|---|---|---|---|---|
| 1 | `outbox_dispatcher.dispatch_pending_outbox_events` (:23) | Beat `dispatch-outbox-events`, every 5 s | `default` / the one worker | None at task level. Batch of 100 rows. |
| 2 | `outbox_dispatcher.process_outbox_event` (:61) | `.delay()` from #1, one per claimed event | `default` (no queue given) | `max_retries=5` declared, never used (G2). DB retry: `attempts` up to 5, backoff 2^attempts s, then status `failed`. |
| 3 | `audit_partition_maintenance.ensure_future_partitions` (:38) | Beat `ensure-audit-log-partitions`, every 86400 s | `maintenance` | None. Creates this month and the next two. |
| 4 | `maintenance.prune_consumed_telemetry_keys` (:168) | Beat, every 3600 s | `maintenance` | None. At most 100 batches of 5000 per run. |
| 5 | `maintenance.prune_collector_nonces_and_heartbeats` (:173) | Beat, every 3600 s | `maintenance` | None. At most 100 batches of 500 per run. |
| 6 | `maintenance.purge_expired_staged_catalog_documents` (:178) | Beat, every 86400 s | `maintenance` | None. |
| 7 | `maintenance.purge_expired_idempotency_keys` (function `purge_expired_idempotency_keys_task`) (:196) | Beat, every 300 s | `maintenance` | None. No-op unless `idempotency_purge_enabled` (default false). |
| 8 | `floorplan_import.run_floor_plan_import_job` (:91) | API `.delay()` on SVG upload (`api/v1/floor_plans.py:352`) | `default` | None. Re-raises after marking the job `failed`. |
| 9 | `floorplan_import.run_spatial_import_job` (:122) | API `.delay()` for DXF and VSDX (`floor_plans.py:354`) | `default` | None. Parser runs in a sandboxed child; Landlock required by default (`catalog_extraction_require_landlock=True`). |
| 10 | `floorplan_import.validate_and_run_raster_import_job` (:161) | API `.delay()` for raster (`floor_plans.py:356`) | `default` | None. |
| 11 | `bulk_import.parse_and_validate_bulk_import_job` (:153) | API `.delay()` in `dispatch_parse_job_or_fail` (`api/v1/bulk_import.py:155`) | `default` | None. |
| 12 | `bulk_import.commit_bulk_import_job` (:158) | API `.delay()` (`bulk_import.py:236`); sweeper #13 | `default` | None. Lease 60 s (`BULK_IMPORT_COMMIT_LEASE_SECONDS`). |
| 13 | `bulk_import.requeue_stuck_bulk_import_commits` (:182) | Beat, every 30 s | `default` | Up to 50 jobs per sweep. |
| 14 | `catalog_extraction.run_catalog_extraction_job` (:22) | API `dispatch_extraction_job` (`api/v1/catalog_extraction.py:296,353`); sweeper #15 | `extraction` | None. Lease and fencing token; attempt cap gives `max_attempts_exceeded`. |
| 15 | `catalog_extraction.requeue_stuck_catalog_extraction_jobs` (:33) | Beat, every 60 s | `default` | `find_jobs_to_dispatch(limit)` bounds the batch. |
| 16 | `power_analytics.snapshot_power_utilization` (:41) | Beat, every 3600 s | `maintenance` | None. 3 hour lookback. |
| 17 | `power_analytics.generate_power_report` (:53) | API `apply_async` (`api/v1/power_analytics.py:311`); sweeper #18 | `reports` | None. DB attempts cap gives `ATTEMPTS_EXHAUSTED`. |
| 18 | `power_analytics.requeue_stuck_power_reports` (:65) | Beat, every 300 s | `maintenance` | Up to 50 jobs, only rows older than 60 s. |
| 19 | `notifications.deliver_notification` (:15) | `apply_async` from `notification_service.dispatch_pending` (`:157`); sweeper #20 | `notifications` | DB: 5 attempts, backoff capped, lease 120 s. |
| 20 | `notifications.redispatch_due_notifications` (:26) | Beat, every 30 s | `notifications` | Up to 100 ids per run. |
| 21 | `notifications.sweep_collector_health` (:43) | Beat, every 60 s | `maintenance` | None. |
| 22 | `notifications.correlate_events` (:57) | Beat, every 60 s | `maintenance` | None. |
| 23 | `itsm.sync_itsm_ticket` (:14) | `apply_async` from `itsm_service.dispatch_pending_tickets` (`:174`); sweeper #24 | `notifications` | DB: attempts up to `MAX_ATTEMPTS` (5), lease 120 s. |
| 24 | `itsm.redispatch_due_tickets` (:25) | Beat, every 30 s | `notifications` | Up to 100 ids per run. |

Line numbers in column 2 are the `@celery_app.task` decorator lines at the baseline commit; the registered name is the stable key.

## B. Ack, duplicates, idempotency, loss, Redis outage, recovery, source of truth

Ack semantics for every row: early acknowledgement by Celery default (G2, G3). A worker killed mid-task loses that message. Only the recovery column says what then finds the work again.

| # | Duplicate exposure | Idempotency mechanism | Lost-task exposure | Redis interruption consequence | Expected recovery or redispatch mechanism (outcome UNVERIFIED) | Durable source of truth |
|---|---|---|---|---|---|---|
| 1 | A second dispatcher run or a second beat could overlap. | `SELECT ... FOR UPDATE SKIP LOCKED` claims rows and sets `processing`. | Rows stay `processing` if #2 messages are lost. | Beat cannot publish; no dispatch. `.delay()` for #2 can raise after the commit marked rows `processing`. | Rows `processing` and older than 5 min are reclaimed on a later run. | `outbox_event` table |
| 2 | Redelivery possible. | Returns early when status is `dispatched`. Handler is a log-and-mark no-op. | Message lost leaves row `processing`. | Same as #1. | 5 min reclaim by #1. | `outbox_event` table |
| 3 | Daily; reruns safe. | `CREATE TABLE IF NOT EXISTS ... PARTITION OF` inside a SQL function. | A missed day is expected to be absorbed by the 3 month lookahead if a later run succeeds; outcome UNVERIFIED, and UNVERIFIED for outages longer than 2 months. | Missed ticks. | Next successful run. | PostgreSQL partitions |
| 4 | Overlap possible. | Batched deletes with `SKIP LOCKED`; no-op while horizon is NULL. | None that affects correctness: a missed run only delays pruning. | Delayed pruning. | Next hourly run. | `telemetry_consumed_key` and state tables |
| 5 | Overlap possible. | Batched deletes with `SKIP LOCKED`; cutoff recomputed each run. | As #4. | Delayed pruning. | Next hourly run. | Nonce and heartbeat tables |
| 6 | Reruns possible. | Deletes rows past retention; expected to be repeatable. Object-store deletion order not inspected: UNVERIFIED. | A missed run delays purge only. | Delayed purge. | Next daily run. | Catalog document rows and storage |
| 7 | Reruns possible. | Default configuration returns without a session. When enabled, deletes expired rows. | None while disabled: NOT APPLICABLE. | Delayed purge when enabled. | Next run. | Idempotency ledger table |
| 8 | Redelivery possible. | `_start` only proceeds when status is `queued` and sets `parsing` first. | **Yes.** No sweeper. A lost message leaves `queued`. A worker killed after `_start` leaves `parsing`. | `.delay()` at the API has no local handler at the call site; the enclosing handler behavior is UNVERIFIED. Content is carried in the message (base64), so a lost message also loses the upload bytes. | None found. Re-upload by the user is the only path found. | `floor_plan_import_job` row (content is NOT durable) |
| 9 | As #8. | As #8. | As #8. | As #8. | As #8. | As #8 |
| 10 | As #8. | As #8. | As #8. | As #8. | As #8. | As #8 |
| 11 | Redelivery possible. | Guard inside `service.run_parse_and_validate` not inspected: UNVERIFIED. | **Yes** after a successful dispatch: no sweeper for parse. Dispatch failure is handled (job `failed_parse`, API 502). | API marks the job `failed_parse` and returns 502 if `.delay()` raises. | None for a lost message after dispatch. | `bulk_import_job` row |
| 12 | Redelivery and sweeper overlap possible. | Atomic lease claim in `service.run_commit`; a live lease is never selected by the sweeper. | Worker killed while holding the lease: #13 is the expected mechanism after the lease expires, if beat, Redis, a worker and the claim all succeed; outcome UNVERIFIED. | API resets the job from `committing` to `validated` and returns 502 if `.delay()` raises. | #13 | `bulk_import_job` row (`committing`, lease column) |
| 13 | Overlap with live delivery possible. | Selects only `committing` rows with an expired lease; the claim decides the winner. | A missed run delays expected recovery only; outcome UNVERIFIED. | Delayed recovery. | Next 30 s tick after Redis returns. | `bulk_import_job` |
| 14 | Redelivery and sweeper overlap possible. | Lease plus fencing token (`claim_token`); a stale worker cannot publish. | Expected mechanism: #15 for queued-too-long and expired-lease rows. | `dispatch_extraction_job` catches the error, logs it and returns false; the API still answers 202. | #15 | `catalog_extraction_job` row |
| 15 | Overlap possible. | The claim, not the sweep, decides who runs. | Expected delay only; outcome UNVERIFIED. | Delayed recovery. | Next 60 s tick. | `catalog_extraction_job` |
| 16 | Overlap possible. | Inserts only missing (bucket, scope) rows. | A missed run is expected to be absorbed by the 3 hour lookback if a later run happens in time; outcome UNVERIFIED, and longer outages may leave gaps (UNVERIFIED). | Gaps possible. | Next hourly run for the lookback window. | Power utilization snapshot tables |
| 17 | Redelivery possible. | Atomic claim in `power_reports.claim_job`; completed jobs are skipped. | Expected mechanism: #18. | API marks the job `failed` (`GENERATION_FAILED`) and returns 502 if `apply_async` raises. | #18 | `power_report_job` row |
| 18 | Overlap possible. | `run_report_job` claims atomically. | Expected delay only; outcome UNVERIFIED. | Delayed recovery. | Next 300 s tick. | `power_report_job` |
| 19 | Redelivery and sweeper overlap possible. | `UPDATE ... RETURNING` claim with `claim_generation` and lease; stale generation cannot finish. External provider side effects can still repeat if a send succeeded before the claim was lost: UNVERIFIED. | Expected mechanism: #20 (`pending`, `retry`, expired `sending`). | Dispatch errors are swallowed; the row is durable. | #20 | `notification_delivery` row |
| 20 | Overlap possible. | Re-dispatch only; the claim in #19 decides. | Expected delay only; outcome UNVERIFIED. | During an outage no notification leaves the system; rows wait. | Next 30 s tick. | `notification_delivery` |
| 21 | Overlap possible. | Not inspected beyond the call chain: UNVERIFIED. | A missed tick delays offline detection. | Delayed detection. | Next 60 s tick. | Collector state tables |
| 22 | Overlap possible. | Not inspected: UNVERIFIED. | A missed tick delays correlation. | Delayed correlation. | Next 60 s tick. | Alarm and event tables |
| 23 | Redelivery and sweeper overlap possible. | Same claim and generation pattern as #19. External ITSM side effects may repeat: UNVERIFIED. | Expected mechanism: #24. | Dispatch errors are swallowed; the row is durable. | #24 | `itsm_ticket` row |
| 24 | Overlap possible. | Re-dispatch only. | Expected delay only; outcome UNVERIFIED. | Rows wait. | Next 30 s tick. | `itsm_ticket` |

## C. Existing automated evidence and unverified behavior

Test names come from a grep for the task function name under `backend/tests`. A test file that imports or calls a task is not proof that the recovery path in column B is covered. No test was run.

| # | Test files that reference the task | Label | Not verified |
|---|---|---|---|
| 1 | `integration/test_outbox.py`; `api/test_floor_plans.py` | TEST REFERENCE FOUND | Behavior under Redis outage; second beat |
| 2 | `integration/test_outbox.py` | TEST REFERENCE FOUND | Worker crash during processing |
| 3 | none by function name | UNVERIFIED | Everything beyond source reading |
| 4 | `integration/test_g4r_replay_ledger.py` | TEST REFERENCE FOUND | Scheduling |
| 5 | `integration/test_collector_retention.py` | TEST REFERENCE FOUND | Scheduling |
| 6 | none by function name | UNVERIFIED | Storage and row deletion ordering |
| 7 | `integration/test_idempotency_purge.py` | TEST REFERENCE FOUND | Scheduling |
| 8 | `api/test_floor_plans.py`, `api/_spatial_helpers.py` | TEST REFERENCE FOUND | Lost message; worker kill; broker failure at upload |
| 9 | `api/_spatial_helpers.py` | TEST REFERENCE FOUND | As #8; sandbox on the deployed kernel |
| 10 | `api/test_floor_plans.py`, `api/_spatial_helpers.py` | TEST REFERENCE FOUND | As #8 |
| 11 | `api/test_bulk_import_dispatch_failures.py` and per-domain import tests | TEST REFERENCE FOUND (file name suggests an API dispatch-failure scenario; assertions not inspected) | Worker kill during parse |
| 12 | `integration/test_bulk_import_real_worker_recovery.py`, `..._real_beat_recovery.py`, `..._real_two_worker_fencing.py`, `api/test_bulk_import_dispatch_failures.py` | TEST REFERENCE FOUND (file names suggest worker-recovery, beat-recovery and fencing scenarios; assertions not inspected, nothing run) | Redis restart behavior; two beats |
| 13 | `integration/test_bulk_import_real_worker_recovery.py`, `..._real_beat_recovery.py`, `integration/test_bulk_import_commit_concurrency.py` | TEST REFERENCE FOUND | As #12 |
| 14 | `api/test_catalog_extraction.py` | TEST REFERENCE FOUND | Worker kill with a real broker |
| 15 | `api/test_catalog_extraction.py` | TEST REFERENCE FOUND | Real beat |
| 16 | none by function name | UNVERIFIED | Gap behavior after a long outage |
| 17 | `api/test_power_analytics.py` | TEST REFERENCE FOUND | Worker kill |
| 18 | none by function name | UNVERIFIED | Sweeper behavior |
| 19 | `api/test_notification_delivery.py` | TEST REFERENCE FOUND | Provider-side duplicates |
| 20 | none by function name | UNVERIFIED | Sweeper behavior |
| 21 | none by function name | UNVERIFIED | Everything beyond source reading |
| 22 | none by function name | UNVERIFIED | Everything beyond source reading |
| 23 | `api/test_operations_api.py` | TEST REFERENCE FOUND | Provider-side duplicates |
| 24 | none by function name | UNVERIFIED | Sweeper behavior |

Tests may reach these paths through service functions or other names that the grep did not match. "None by function name" means no match, not an absence of coverage.

## Evidence classification summary

Counts by strongest label in section C: TEST REFERENCE FOUND 16 (tasks 1, 2, 4, 5, 7 to 15, 17, 19, 23); UNVERIFIED 8 (tasks 3, 6, 16, 18, 20, 21, 22, 24); TEST EVIDENCED 0. The counts describe files located by grep. They imply no execution and no passing result.

## What this matrix does not claim

- No exactly-once or at-most-once guarantee for any task.
- No measured throughput, queue wait, memory or recovery time.
- No statement about what runs in any deployed environment.
- No claim that any task recovers. The matrix records mechanisms found in source and the outcomes expected from them. Recovery outcomes are UNVERIFIED until controlled fault testing, and a test reference found does not change that.
