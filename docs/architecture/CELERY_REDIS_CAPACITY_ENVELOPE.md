# Celery and Redis capacity envelope

**Status:** documentation only, Revision 04, part of [ADR-0014](ADR-0014-celery-redis-operational-envelope.md). Source baseline `main@49f88a0e769f8e34894fc395d9bcb03abf29eddd`.

**No capacity has been measured.** No load test, benchmark, container start, staging run or production inspection backs any row below. Every measured quantity is marked UNMEASURED, and every deployment-dependent value is marked UNKNOWN. This document contains no throughput, latency, memory, CPU or recovery-time figure and none may be inferred from it.

## Configured limits found in source

These are settings in code or Compose, not observed capacity. Each is SOURCE VERIFIED.

| Item | Value | Where |
|---|---|---|
| Worker services | 1 | `docker-compose.yml`, `docker-compose.production.yml` |
| Beat services | 1 | same |
| Consumed queues | `default`, `maintenance`, `extraction`, `reports`, `notifications` | worker `-Q` flag |
| Declared but unconsumed queues | `polling`, `telemetry`, `alarms`, `imports`, `high_priority` | `celery_app.py` |
| Production worker flags | `--prefetch-multiplier=1`, `--max-tasks-per-child=100` | production Compose |
| Development worker flags | none beyond `-Q` | `docker-compose.yml` |
| Worker concurrency | not set; Celery default applies | UNKNOWN for a deployed container |
| Outbox batch | 100 rows per run; reclaim after 5 min in `processing`; 5 attempts | `outbox_dispatcher.py` |
| Bulk-import sweeper | up to 50 jobs per sweep; commit lease 60 s | `bulk_import/limits.py` |
| Notification and ITSM sweepers | up to 100 ids per run; lease 120 s; 5 attempts | `notification_service.py`, `itsm_service.py` |
| Power report sweeper | up to 50 jobs per run; rows older than 60 s | `power_analytics.py` |
| Collector retention | batches of 500, up to 100 batches per run | `maintenance.py` |
| Replay-ledger prune | batches of 5000, up to 100 batches per run | `maintenance.py` |
| Floor-plan upload | file bytes travel in the task message as base64; caps of 20 MB (DXF, VSDX, raster) and 5 MB (SVG) are stated in the task module docstring | `floorplan_import.py` (the cap enforcement itself was not inspected: UNVERIFIED) |
| Readiness Redis probe | PING, 2 s connect timeout | `db/health.py` |
| Login-throttle Redis client | 1 s connect and socket timeout; fails open | `login_throttle.py` |
| Beat intervals | 5 s to 86400 s, 14 entries | `celery_app.py` |

## Measured quantities

| Quantity | Value | Status | Why it matters |
|---|---|---|---|
| Task throughput per worker, by task | none | UNMEASURED | Sets how many sweeper-dispatched jobs a 30 s tick can absorb |
| Queue wait at 1, 5 and 20 concurrent jobs, by queue | none | UNMEASURED | RFC audit item for extraction and floor-plan import |
| Worker memory, idle and loaded | none | UNMEASURED | Decides `--max-tasks-per-child` and container limits |
| Redis memory with realistic backlog | none | UNMEASURED | A floor-plan message carries up to 20 MB of base64 content |
| Redis behavior on restart (messages kept or lost) | none | UNKNOWN | Persistence is not configured |
| Time from worker kill to sweeper recovery, by pipeline | none | UNMEASURED | Lease and tick values give an upper bound only on paper |
| Beat behavior after Redis outage (missed tick replay) | none | UNVERIFIED | Decides gap risk for tasks 16 and 21 |
| ClamAV signature-load time, memory and p95 scan latency by PDF size | none | UNMEASURED | RFC audit item |
| Task failure and retry rate | none | UNMEASURED | No metric for it exists in source (the only Celery-related metric surface is `/api/v1/health/metrics`, which reports request metrics and the database pool, not queues) |
| Queue depth | none | UNMEASURED | No source of queue depth is exposed by the application |
| Number of outbox rows in `processing` | none | UNMEASURED | Visible only by a database query |

## Provisional design targets

RFC v2 section 2.5 asks S4 to publish provisional design targets marked unmeasured. The owner's S4 authorization forbids inferred capacity, so this document names the target dimensions and sets **no value**. Each value is an owner decision after the staging benchmark (S6).

| Dimension | Target value | Status |
|---|---|---|
| Concurrent floor-plan imports per worker | none set | UNMEASURED, owner decision after S6 |
| Concurrent catalog extractions per worker | none set | UNMEASURED, owner decision after S6 |
| Acceptable queue wait, by queue | none set | UNMEASURED, owner decision after S6 |
| Worker memory ceiling | none set | UNMEASURED, owner decision after S6 |
| Redis memory ceiling and backlog bound | none set | UNMEASURED, owner decision after S6 |
| Worker kill to sweeper recovery, by pipeline | none set | UNMEASURED, owner decision after S6 |
| Datasheet scan latency by PDF size | none set | UNMEASURED, owner decision after S6 |

## Reproducible measurement protocol

This protocol is a procedure, not a result. No step has been run and this document authorizes none. Capacity stays UNKNOWN and UNMEASURED until the owner authorizes a run and the results are reviewed.

### Isolation and authorization

Every step below runs only on **separately authorized, disposable, isolated infrastructure**. This applies in full to the disruptive scenarios: Redis flush (step 5), worker termination (step 4), additional beat instances (step 6) and ClamAV interruption (step 7). Without that authorization, do not run them.

The isolated environment must have:

- Synthetic data only. No production or customer data, and no copy of either.
- Its own Redis instance and its own PostgreSQL instance. Neither is shared with staging or production.
- Its own queue names or its own Redis database, so no message can reach a shared worker.
- Real external integrations disabled: notification providers, ITSM endpoints, collectors and any outbound webhook. Use inert stubs under the test's control.
- No network path to shared staging or production dependencies.

A database snapshot alone is insufficient. A snapshot restores PostgreSQL state, but it does not isolate Redis, queues, workers, schedulers or outbound integrations, and it does not stop a disruptive step from reaching a shared dependency.

### Preconditions

Written owner authorization for the specific environment. The exact commit, image digests, Compose files, and Celery, Redis and Python versions recorded before the first run. Production ClamAV left in `required` mode. No change to the Compose files or source under test. A run plan, written before the first run, that fixes the values this protocol leaves to the owner: observation windows, tolerances and job counts.

### Procedure

Run each step three times from a clean start, and keep every run. The seven steps are unchanged from Revision 02.

1. **Baseline.** Start the stack with no load. Record per-service CPU and memory at idle. Record the effective worker command, concurrency and Redis configuration (`CONFIG GET` for persistence and memory settings).
2. **Queue wait and duration.** For floor-plan import, catalog extraction and bulk-import commit, submit 1, then 5, then 20 concurrent jobs of one fixed input per type. Record enqueue, start and end times from the job rows, and worker and Redis memory at peak.
3. **Redis backlog.** Stop the worker, enqueue N maximum-size floor-plan uploads (N set in the run plan), record Redis memory, restart the worker and record drain time.
4. **Worker kill.** For each lease-protected pipeline, terminate the worker process while a job holds its lease. Record the job status over time and the time until the sweeper completes or abandons the job.
5. **Redis interruption.** Stop Redis for a fixed interval and restart it, then record which queued messages, scheduled ticks and results survive. Repeat with a flush. Record `/api/v1/health/ready` and the container health checks throughout.
6. **Second beat.** Start a second beat process for a fixed interval, count duplicate scheduled dispatches and sweeper outcomes, then stop it.
7. **Scanner.** Upload PDFs of several sizes with ClamAV in `required` mode and record latency per size. Interrupt `clamav` once and record the upload response.

### Warm-up and sampling conventions

- **Warm-up.** Before the measured window of steps 2 and 3, run the same job type until queue depth, worker memory and Redis memory stay within a tolerance for a consecutive run of samples. The tolerance and the run length are written in the run plan. Warm-up samples are recorded and excluded from the reported figures.
- **Steady window.** The measured window begins after warm-up and ends at a time fixed in the run plan. Report on that window only.
- **Sampling.** Sample resource metrics (CPU, memory, queue depth) at one fixed interval for the whole run. Take latency and queue wait per job from the job rows, not from sampling. Record the clock source and keep all hosts on one synchronized time source.
- **Repeats.** Report each of the three runs separately. Do not average away a run that differs; record it.

### Metrics

- **Throughput:** jobs completed per second over the steady window, by task.
- **Queue wait:** start time minus enqueue time, per job.
- **Latency:** end time minus enqueue time, per job, and scan latency per PDF size.
- **Percentiles:** p50, p95 and p99 of queue wait and latency, with the sample count beside each. A percentile over too few samples is marked as such and is not used for a conclusion.

### Duplicate, lost-task and recovery accounting

Reconcile each run against its own declared **observation cutoff**: one UTC instant, written in the run plan before the run, at which every job is classified. Classify each distinct submitted job identifier once, from job rows, attempt and lease columns, and logs.

#### Primary outcomes

Each distinct submitted job identifier falls into exactly one of these five categories at the cutoff:

1. **Successful once.** Exactly one successful completion of the job's effect is recorded.
2. **Successful multiple times.** More than one successful completion of the job's effect is recorded.
3. **Terminal failure.** A terminal failure status is recorded and no successful completion is recorded.
4. **Outstanding.** No terminal status is recorded at the cutoff: the job is queued, running, waiting on a retry or lease, or not yet picked up.
5. **Unclassified.** The evidence is inconsistent or insufficient to place the job in categories 1 to 4.

A successful completion means a recorded completion of the job's effect, not an execution attempt. A second attempt that finds the job already complete and does nothing is a duplicate attempt (see supplementary dimensions), not a second completion.

**Precedence.** Apply in this order and stop at the first match:

1. Unclassified, if the rows and logs for the job conflict, the completion count cannot be determined, or the identifier is missing from the records.
2. Successful multiple times, if two or more successful completions are recorded.
3. Successful once, if exactly one is recorded. A later failed duplicate attempt does not change this.
4. Terminal failure, if a terminal failure is recorded and no success is.
5. Outstanding, otherwise.

**Reconciliation.** The primary categories must satisfy:

submitted distinct jobs = successful once + successful multiple times + terminal failures + outstanding + unclassified

The equation must hold exactly for every run and every task. A run in which it does not hold is invalid: find the counting error before using the run. A non-zero **unclassified** count must be investigated and resolved, by correcting the classification or by recording the specific limitation, before the measurement is accepted. An outstanding job at the cutoff is not a lost job. It is unresolved at that instant and may be delayed, queued, running or retrying.

#### Supplementary dimensions

Track these separately for each run. They describe how jobs reached their primary outcome. **Do not add them to the primary total**; one job can appear in several of them.

- **Sweeper recovery:** jobs whose first dispatch did not run and that a sweeper re-dispatched, and the count of sweeper dispatches.
- **Manual intervention:** jobs that needed a person's action, and what the action was.
- **Duplicate execution attempts:** attempts beyond the first for the same job, whether or not they changed anything.
- **Duplicate external side effects:** effects applied more than once at a stubbed external endpoint (notification, ITSM). Count them at the stub, not from application rows alone.
- **Recovery duration:** time from the injected fault to the job's terminal status, per recovered job.
- **Retry counts:** the stored attempt count per job.
- **Confirmed message loss:** see the next subsection.

#### Confirmed message loss

Message loss is a claim about one broker message. Do not infer it from an outstanding or failed job. Classify a message as **confirmed lost** only when all of the following are recorded:

1. The job row exists and was eligible for execution when the message was published.
2. Evidence that the message was published: an API or dispatcher log line, or a broker publish record, for that job identifier.
3. Evidence that no execution attempt followed: no attempt count increase, no claim or lease record, and no worker log line for the identifier.
4. Evidence that the message is not waiting: the queue and unacknowledged-message state were inspected after the observation window, and the identifier is absent. Queue inspection counts the message as present if it is queued or held by a worker.
5. Evidence that the worker and, where a sweeper is involved, beat were running throughout the observation window, and that the window exceeded the expected sweeper interval plus lease, as written in the run plan.

Distinguish the neighbouring states by their evidence:

- **Delayed or queued:** the message is present in the queue, or the job row is eligible and the next sweeper tick has not yet occurred.
- **Running:** a live lease or claim token and an incremented attempt count exist.
- **Failed:** a terminal failure status with a stored failure code exists.
- **Retrying:** a retry status with a future next-attempt time exists.

If the evidence for confirmed loss is incomplete, the message is **loss not established** and is reported as such. A job whose first message was confirmed lost and that a sweeper later completed is **successful once** in the primary total, and also counts under confirmed message loss and sweeper recovery in the supplementary dimensions.

#### Tasks without durable job identifiers

Some tasks have no job row: the scheduled retention, sweep and snapshot tasks and the sweepers themselves. For these, the primary reconciliation uses a **controlled synthetic run identifier** in place of a job identifier:

1. Before the run, seed synthetic records that the task is expected to act on (for example expired synthetic rows) and tag each with a unique run identifier written in the run plan.
2. Define for each seeded record, before the run, which end state counts as success (for example deleted, or inserted once).
3. At the cutoff, classify each seeded record with the same five categories and the same precedence, using the end state of the record.
4. Where a task acts on no record that can be seeded, observe the task through its logged invocation with the run identifier in a test-only log field, if the task source already logs one. Do not change the source to add one. If neither a record nor a log line can be correlated, the task is reported as **not measurable by this protocol**.

Report every measurement limitation beside the result: the identifier method used, what the method cannot distinguish (for example a task that ran twice with the same effect), and any task reported as not measurable.

#### Hypothetical illustration

The numbers below are **hypothetical**, invented only to show the arithmetic, and say nothing about measured platform performance.

A run submits 10 distinct jobs. At the cutoff: 6 are successful once, 1 is successful multiple times, 1 is a terminal failure, 2 are outstanding and 0 are unclassified. Check: 6 + 1 + 1 + 2 + 0 = 10, so the run reconciles. Separately, one of the 6 successful jobs was completed after a sweeper re-dispatch, and one job had three attempts. Those two facts go in the supplementary dimensions and are not added to the 10.

### Abort conditions

Stop the run at once, record the reason and do not resume it, if any of these occurs:

- Any traffic to a non-isolated host, shared Redis, shared PostgreSQL or a real external integration.
- Any non-synthetic data in the environment.
- A resource limit in the run plan is reached on the host (disk, memory or open connections), or the host becomes unresponsive.
- The primary reconciliation does not hold, or the unclassified count is not zero and the cause is not understood.
- An action not listed in the run plan would be needed to continue.
- The owner withdraws authorization.

### Restoration and cleanup verification

After each run, and before the next, verify and record: all test processes and containers are stopped and removed; the additional beat instance is gone; Redis and PostgreSQL are restored to the clean starting state or destroyed with their volumes; queues are empty; no scheduled task remains from the run; the Compose files and source still match the recorded commit and digests; and no test credential remains. A run whose cleanup is unverified invalidates the next run.

### Evidence redaction and retention

- Redact credentials, tokens, connection strings, hostnames, personal data and any raw payload from logs and captures before they leave the isolated environment.
- Keep raw evidence in restricted-access storage for a retention period set by the owner, and delete it when that period ends.
- Publish only **reviewed, sanitized summaries**. Do not publish raw data.
- Each summary names the commit, image digests, hardware, run identifiers, the three runs, and any aborted or invalidated run.
- Thresholds derived from the data are owner decisions.

### Not part of this protocol

Production runs, any change to the Compose files or application source under test, and any use of the results as a guarantee.

## Observability gaps

SOURCE VERIFIED by absence in source: no queue depth metric, no task success or failure counter, no beat last-tick age, no outbox backlog metric. Deployment-time monitoring may add them; that is UNKNOWN.
