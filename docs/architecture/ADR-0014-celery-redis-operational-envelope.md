# ADR-0014: Retain Celery and Redis (Option B) and record the operational envelope

**Status:** Retaining Celery and Redis under Option B is the owner-approved architecture direction (#195, OD-7). Documentation acceptance and publication are pending. This ADR does not imply implementation acceptance or operational qualification. Authority: [#195 owner decision record](https://github.com/AhmedMahmoud2222/DCIM/issues/195#issuecomment-7241862686) (OD-7, S4) and [execution authorization](https://github.com/AhmedMahmoud2222/DCIM/issues/195#issuecomment-7241985325). The execution authorization covers documentation only.
**Source baseline:** `main@49f88a0e769f8e34894fc395d9bcb03abf29eddd`. The accepted architecture baseline named by the owner is `df6e3bd1f5ee919a5fa7332158b1f93eb7943f8a`; the task registrations are identical at both commits (24 `@celery_app.task` declarations).
**Specification sources:** RFC v2 section 2.5, RFC v2.1 section 6 and RFC v2.2 (recovered from #195 by Codex). The v2.1 evidence boundary applies: source facts are stated as verified, and task-level recovery behavior is a hypothesis unless inspected test assertions evidence it (see the labels below). Later owner records govern authorization.
**Scope limit:** this ADR changes no service, Compose file, setting or code. It records a decision and the evidence behind it. It states no measured capacity and no verified runtime recovery behavior. Capacity is UNKNOWN and UNMEASURED until an owner-authorized staging benchmark (S6).

Evidence labels used here and in the linked documents:

- **SOURCE VERIFIED**: a mechanism read in the cited file at the baseline. This confirms that the code exists and what it does when it runs. It does not show how the system behaves under a real fault.
- **TEST REFERENCE FOUND**: a test file or helper that names the task or scenario was located by search. The assertions were not inspected and nothing was run. This label implies neither execution nor a passing result.
- **TEST EVIDENCED**: specific inspected test assertions exercise the stated behavior. Even then the test was not run for this ADR. No row in these documents currently carries this label.
- **UNVERIFIED**: plausible, not shown. Untested runtime outcomes, including every end-to-end recovery outcome, sit here until controlled fault testing.
- **UNKNOWN**: no basis to state.
- **NOT APPLICABLE**.

Source-confirmed mechanisms and untested runtime outcomes are kept apart throughout: a lease column, a sweeper query and a claim statement are mechanisms; whether work actually resumes after a fault is an outcome.

## Decision

Keep Celery as the background-job runner and Redis as its broker and result backend. Do not replace either service, and do not put ClamAV behind a Compose profile in the production path. Treat the decision as Option B from the #195 RFC: keep the stack and document its envelope. Option A (remove or replace Celery and Redis) stays open for reassessment under the triggers below.

## Context

Compose runs seven long-lived services: PostgreSQL, Redis, API, Celery worker, Celery beat, ClamAV for datasheet scanning and the frontend. Redis serves three roles in source:

1. Celery broker and result backend (`backend/app/infrastructure/celery_app.py:14`, both set to `settings.redis_url`). SOURCE VERIFIED.
2. Login throttle counters (`backend/app/application/login_throttle.py`, fail-open on any Redis error). SOURCE VERIFIED.
3. A readiness dependency (`backend/app/db/health.py::check_redis`, PING with a 2 second connect timeout). SOURCE VERIFIED.

Twenty-four tasks are registered. Fourteen run on a beat schedule and ten are dispatched on demand. The membership matches the RFC v2 section 2.5 inventory exactly (24 of 24 names). See the [delivery and recovery matrix](CELERY_TASK_DELIVERY_RECOVERY_MATRIX.md).

## Rationale

- Every task body that changes durable state records its state in PostgreSQL first or claims its work with a database compare-and-set (lease and fencing columns for bulk-import commit, catalog extraction, power reports, notifications and ITSM; row status for outbox and floor-plan import). The broker carries a hint to do work, and PostgreSQL holds the work. SOURCE VERIFIED per task in the matrix.
- Of the fourteen beat entries, six are dispatchers or sweepers that re-find due work in PostgreSQL (outbox, bulk-import commit, notifications, ITSM, catalog extraction, power reports), six are retention or insert-if-missing maintenance jobs, and two are scheduled evaluators (collector health sweep, event correlation). These six pipelines therefore have a recovery mechanism that does not depend on broker durability. SOURCE VERIFIED for the sweeper queries. Whether work resumes after a real fault is an outcome that stays UNVERIFIED until controlled fault testing.
- Replacing the runner would move the same lost-message and duplicate-delivery questions to a new component. The owner has not supplied a measured workload that justifies that cost. The RFC audit asked for envelope measurement before an A-versus-B decision; those measurements do not exist (see the [capacity envelope](CELERY_REDIS_CAPACITY_ENVELOPE.md)).
- Production ClamAV scanning stays mandatory. `catalog_pdf_scan_mode` defaults to `required` and the settings validator rejects any other value when `ENVIRONMENT=production` (`backend/app/core/config.py:158` and `:254-255`). SOURCE VERIFIED.

## Responsibilities

| Component | Responsibility | Not responsible for |
|---|---|---|
| Redis broker | Carry task messages for the five consumed queues | Durable job state, ordering across queues, exactly-once delivery |
| Redis result backend | Store task return values under Celery defaults | Job status shown to users (the API reads PostgreSQL job rows) |
| Celery worker (one Compose service) | Consume `default`, `maintenance`, `extraction`, `reports`, `notifications` | The `polling`, `telemetry`, `alarms`, `imports` and `high_priority` queues (declared, never consumed by the shipped Compose command) |
| Celery beat (one Compose service) | Publish 14 interval schedules | Replaying ticks missed while beat or Redis was down (UNVERIFIED) |
| PostgreSQL | Durable job rows, leases, retry counters, outbox | Delivering the message that starts a worker |

Claims about Celery's default behavior (early acknowledgement, no replay of missed beat ticks, default result expiry) rest on Celery's documented defaults. The application sets none of `acks_late`, `task_reject_on_worker_lost`, `visibility_timeout`, `task_time_limit`, `task_soft_time_limit`, `autoretry_for`, `result_expires` or `task_ignore_result` (grep of `backend/app`, SOURCE VERIFIED). The behavior of the pinned Celery build (`celery[redis]>=5.7.0`, `backend/pyproject.toml:18`; the resolved version was not inspected) is UNVERIFIED.

## Queue routing and workers

- Declared queues: `default`, `maintenance`, `polling`, `telemetry`, `alarms`, `imports`, `reports`, `notifications`, `high_priority`, `extraction`. SOURCE VERIFIED.
- Consumed by the shipped Compose worker: `default,maintenance,extraction,reports,notifications`. SOURCE VERIFIED in both `docker-compose.yml` and `docker-compose.production.yml`.
- A task sent without an explicit queue goes to `default` (`task_default_queue`). The outbox, bulk-import and floor-plan tasks do this. SOURCE VERIFIED.
- Production adds `--prefetch-multiplier=1 --max-tasks-per-child=100` to the worker command. The development Compose file does not. SOURCE VERIFIED.
- The worker concurrency setting is not set in either Compose file, so Celery's default applies. The value in a deployed container is UNKNOWN.
- A worker aborts startup before consuming any task if the registry ledger check fails or takes longer than 30 seconds (`backend/app/infrastructure/registry_bootstep.py`). SOURCE VERIFIED. A test exists for the startup path (`backend/tests/integration/_celery_startup_diagnostics.py`); it is a diagnostics helper and its pass state is UNVERIFIED.

## Three configuration layers

The RFC v2.1 distinction is kept. Only the first two layers were read.

| Layer | Source | Worker flags | Beat schedule file | ClamAV |
|---|---|---|---|---|
| 1. Development Compose | `docker-compose.yml:146` (worker), `:171` (beat) | `-Q default,maintenance,extraction,reports,notifications`; no `--prefetch-multiplier`, no `--max-tasks-per-child` | `/tmp/celerybeat-schedule` | `clamav` unprofiled; `CATALOG_PDF_SCAN_MODE` defaults to `required` |
| 2. Checked-in production Compose | `docker-compose.production.yml:176` (worker), `:206` (beat) | same `-Q` plus `--prefetch-multiplier=1 --max-tasks-per-child=100` | `/tmp/celerybeat-schedule` | `clamav` unprofiled; `ENVIRONMENT=production` rejects any scan mode but `required` |
| 3. Effective deployed runtime | not inspected | UNVERIFIED | UNVERIFIED | UNVERIFIED; CI `compose_smoke.py verify_clamav` (run by `.github/workflows/deployment-validation.yml`) covers the container path only |

All rows of layers 1 and 2: SOURCE VERIFIED.

## Ephemeral beat schedule

Beat writes its schedule database to container-local `/tmp/celerybeat-schedule` in both Compose files. A beat container replacement starts with an empty schedule file. All 14 entries are fixed-interval, so beat rebuilds them from `celery_app.py`. Whether a restart delays the next tick of a daily task (for example `ensure_future_partitions`, `purge_expired_staged_catalog_documents`) by up to a full interval is UNVERIFIED. The 3 month lookahead of `ensure_future_partitions` limits the audit-partition exposure on paper; it is not measured.

## Audit partitioning versus telemetry compaction

Two retention designs coexist, and the choice between them is currently implicit in the code:

- **Audit log:** monthly partitions created ahead of time through the `SECURITY DEFINER` function `dcim_create_audit_log_partition`, owned by `dcim_retention_admin`. The scheduled task `ensure_future_partitions` only creates future partitions; it never drops or archives one. SOURCE VERIFIED (`audit_partition_maintenance.py`, `scripts/bootstrap_privileged_roles.sql`).
- **Telemetry:** row deletion and daily compaction in `backend/app/application/telemetry_retention.py`, plus two scheduled prune tasks for collector rows and consumed-key tombstones (`prune_collector_nonces_and_heartbeats`, `prune_consumed_telemetry_keys`). Compaction itself is not a Celery task in the 24-task inventory. SOURCE VERIFIED for the module and the two prune tasks; the way compaction is triggered was not traced for this ADR and is UNVERIFIED.

Trade-off recorded: privileged partitioning protects the low-volume, compliance-driven audit table and needs a database role split and a scheduled task; row deletion and compaction suit the high-volume telemetry path and need no privileged role but rely on batch deletes, `SKIP LOCKED` and the tombstone ledger. This ADR keeps both as they are. It changes neither model, and it names the choice so a later reader does not have to infer it.

## Operational assumptions

1. One worker service and one beat service run. Running two beat processes would publish scheduled tasks twice. A TEST REFERENCE FOUND exists for two workers on bulk-import commit (`integration/test_bulk_import_real_two_worker_fencing.py`), not for two beats; its assertions were not inspected. Behavior with two beat processes is UNVERIFIED.
2. Redis has no persistence configuration in either Compose file: the service uses the stock `redis:7` image with no command override and no named volume. What survives a Redis restart is UNKNOWN for a deployed host.
3. Redis is reachable from the API, worker and beat at `redis://redis:6379/0` inside the Compose network. Production restricts the host port to `127.0.0.1:6379`. SOURCE VERIFIED.
4. PostgreSQL is the source of truth for every job that has a job table. See the matrix column "Durable source of truth".
5. The deployed configuration may differ from the checked-in Compose files. It is UNVERIFIED here; no environment was inspected.

## Failure modes and recovery limits

| Failure | Consequence | Recovery limit |
|---|---|---|
| Redis down when the API dispatches | Bulk-import upload and power-report request mark the job failed and return 502. Catalog extraction, notification and ITSM dispatch swallow the error and leave a durable row. Floor-plan import has no local handler at the call sites and no sweeper, so the job stays `queued`. | Sweepers exist for catalog extraction, notifications, ITSM, power reports and bulk-import commit. None exists for floor-plan import or bulk-import parse after a lost dispatch. SOURCE VERIFIED. |
| Redis down while beat is running | Scheduled ticks cannot be published. | Whether ticks are replayed after Redis returns is UNVERIFIED. Each sweeper is expected to re-query PostgreSQL on its next tick if beat, Redis and a worker are available; the outcome is UNVERIFIED. |
| Redis restarted or flushed | Queued messages may be lost. | Depends on persistence settings, which are UNKNOWN. |
| Worker killed after it acknowledged a message | The message is not redelivered by the broker (early acknowledgement is the Celery default; SOURCE VERIFIED that the app does not override it). | Bulk-import commit, catalog extraction, power reports, notifications, ITSM and the outbox have a recovery mechanism: a durable row with a lease or status column plus a beat sweeper. Recovery is expected only if the row exists and is eligible, beat runs, Redis accepts the sweeper's dispatch, a worker is available and the claim succeeds. The outcome is UNVERIFIED until controlled fault testing. Floor-plan import and bulk-import parse have no sweeper, so a job whose worker died after acknowledgement may stay in a non-terminal state (for example `parsing`). Other cases are in the matrix. |
| Worker or beat process absent while Redis is up | Worker and beat availability are outside the readiness probe. `/health/ready` may remain successful while they are down, provided PostgreSQL and Redis pass. | Only the Compose container health checks (`celery inspect ping`) address them. |
| Duplicate delivery | Possible for any task. | Task bodies use claims, status guards or insert-if-missing logic. The matrix records, per task, which one, as a source-confirmed mechanism. No exactly-once guarantee is made or implied. |

## Reassessment triggers

Reopen this decision if any of the following occurs and is recorded by the owner:

1. A measured workload (see the capacity envelope) shows queue wait, worker memory or Redis memory outside an owner-approved bound.
2. A task is added that cannot be made idempotent or lease-guarded, or one needs delivery guarantees the broker cannot give.
3. A deployment requires high availability for Redis, worker or beat that the single-service Compose model cannot provide.
4. The matrix is found wrong for a task by a reproduced failure, or a staging fault test (S3, S6, #255, #300) contradicts a recovery row.
5. A security review rejects Redis as the shared store for throttling and brokering.
6. The Celery or Redis major version is upgraded.

## Consequences

- No service, setting or Compose change follows from this ADR.
- Open items stay open: floor-plan import and bulk-import parse have no recovery sweeper, worker concurrency is unrecorded, Redis persistence is unrecorded, and there is no metric for queue depth. Each is a candidate follow-up issue for the owner to authorize; none is authorized here.
- Migration 0057 stays on production HOLD under #214. Holds #300, #358, #373 and #374 are unchanged.

## Links

- [Task delivery and recovery matrix](CELERY_TASK_DELIVERY_RECOVERY_MATRIX.md)
- [Capacity envelope](CELERY_REDIS_CAPACITY_ENVELOPE.md)
- [Operations: Redis and Celery runtime semantics](../OPERATIONS.md#redis-and-celery-runtime-semantics)
