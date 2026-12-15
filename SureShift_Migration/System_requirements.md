# Migration Tool — System & Storage Requirements

Scope: Salesforce/Zoho/Zendesk/HubSpot record migration and file/attachment migration through the four registered CRM adapters (`migration_routes.py`, `file_migration_routes.py`, `file_adapters/`, `cross_crm_file_migrator.py`).

Runtime versions and state paths below are taken from the repository. Hardware figures are deliberately presented as initial planning values only; no representative production load test is included in this repository.

---

## 1. Baseline (works today, no code changes)

| Resource | Minimum | Recommended |
|---       |---      |---          |
| CPU      | 2 vCPU  | 4 vCPU      |
| RAM      | 4 GB    | 8 GB        |
| Disk (app + logs) | 10 GB | 20 GB SSD |
| Disk (scratch/staging) | see §3 | see §3 |
| Python   | 3.11 (matches the backend Docker image) | 3.11 |
| Node.js  | 20 (matches the frontend Docker image) | 20 |
| Network  | outbound HTTPS to Salesforce/Zoho/Zendesk/HubSpot APIs | same, plus stable long-lived connections (no aggressive idle-kill) |

These are starting points, not load-test guarantees. Capacity depends on record width, file sizes, CRM rate limits, and concurrent runs. SureShift checkpoints records to SQLite and processes writes in segments, but source extraction and payload construction still retain substantial per-object data in memory.

AI Auto-Map uses Ollama for embedding-based suggestions; the `mxbai-embed-large` model must be available to the backend. Ollama can run on a separate host, and its CPU/RAM/GPU needs are model/runtime-specific and are not included in the baseline above. LLM reranking is optional.

---

## 2. Memory (RAM)

### 2.1 Record extraction/upload — the primary RAM driver

```python
# salesforce_migrator.py :: extract()
source_records = []
while url:
    ...
    source_records.append(flat_rec)   # entire object's record set, in memory
```

`extract()` accumulates **every record for the object being migrated** into
one Python list before validation or upload starts. The run store freezes
these rows to SQLite for resume, but the active request still holds source
records and built payloads in memory during that job.

- **RAM driver:** flat size of one object's full record set (not the whole
  migration — jobs run per-object, sequenced by `sort_jobs_by_dependency`).
- **Sizing:** there is no benchmarked bytes-per-record figure in the codebase. Measure peak RSS with representative records and add headroom for the largest object's extracted rows, payload list, validation/transformation copies, and runtime overhead.
- **Write concurrency:** `ResumableRunner` sends bounded segments and checkpoints them before moving on; it does not eagerly submit every CRM write chunk at once. Segment size is derived from the job batch size and target CRM limit.

Do not use the historical fixed RAM estimates for capacity planning without a workload-specific load test. These requirements vary with record shape, selected fields, and CRM payload expansion.

### 2.2 File migration

```python
semaphore = asyncio.Semaphore(concurrency)   # CRM adapter-specific, commonly 4–6
```

- Download concurrency and per-file size limits are adapter-specific. Salesforce streams files above its 25 MiB inline threshold and has a 2 GiB multipart ceiling; Zoho, Zendesk, and HubSpot have different per-file target limits.
- Small file paths may buffer file contents; large-file streaming reduces RAM but uses local scratch disk. Size scratch capacity for the total staged file volume in a transfer, not only the number of files currently in flight.
- Check the relevant adapter for its exact API limits and streaming path before sizing a production environment.

---

## 3. Disk (scratch/staging space)

### 3.1 File staging — temporary per-transfer directory

The cross-CRM file migrator creates a temporary staging directory for a transfer and removes it when the operation settles. Files can remain staged until the larger transfer finishes, so scratch-disk use is driven by the total bytes downloaded in that transfer, not only the number of concurrent requests.

**Sizing:** estimate the sum of source file sizes for the largest expected transfer, multiply by concurrent transfers, and add headroom. There is no single cross-CRM maximum file size: Salesforce supports streaming/multipart up to its 2 GiB ceiling, while Zoho, Zendesk, and HubSpot have smaller adapter-specific upload limits. Verify the system temp directory is disk-backed and has sufficient free space.

### 3.2 Validation staging — SQLite per session

```python
db_path = get_db_path(session_id)   # SureShift_staging_databases/<crm>/<object>/<session_id>.db
conn = sqlite3.connect(db_path)
```

- One `.db` file per validation session, holding every extracted record
  (valid + invalid) as JSON text in a SQLite table.
- **Cleaned automatically:** the backend lifespan task sweeps hourly and removes validation staging DB files older than seven days by default. `POST /api/admin/staging/cleanup` can trigger cleanup with a custom age.
- **Sizing:** database size is driven by serialized row data and indexes. The historical 1.2–1.5× multiplier is only an unverified planning estimate; measure with representative records before setting production quotas.
- **Concurrency:** SQLite handles one writer at a time per file — concurrent
  *different* sessions are fine (separate `.db` files), but don't point
  multiple workers at the same session's `.db`.

**Recommendation:** size for all sessions created during the seven-day retention window, plus database overhead and headroom. Keep the staging volume persistent while a validation session may be used for revalidation or download.

### 3.3 Migration runs, ID maps, and report spool

- **Run databases:** `SureShift_staging_databases/runs/{user_id}/{run_id}.db` by default (or `SURESHIFT_RUNS_DIR`). They hold frozen source data, results, errors, edits, and file checkpoints. No automatic age-based run cleanup is configured; define a retention policy that preserves unfinished/recoverable runs.
- **ID maps:** `SureShift_id_maps/` stores source-to-target relationships needed by later migration runs. These files have no automatic cleanup and can grow over time.
- **Pending reports:** `pending_reports/` (or `REPORT_SPOOL_DIR`) can hold audit files while Supabase is unavailable; History sync removes them after successful upload.
- Put all required state directories on persistent, access-controlled storage. Back up according to recovery requirements and monitor free disk space.

---

## 4. CPU

Both extraction and file transfer are I/O-bound (async network calls), so
CPU is rarely the constraint. The measurable CPU costs:

- **Base64 encode/decode** for small-file uploads and record payloads —
  noticeable at high file/record counts but not a bottleneck below a few
  thousand concurrent operations.
- **ZIP building** for Bulk API batches (`_build_zip_batch`) — bounded by
  `MAX_BULK_BATCH_BYTES` (4.5MB) per batch, done sequentially in the batch
  submission loop, so this never spikes.
- **JSON parse/serialize** at record-migration volume (validation, payload
  building) — the main CPU line item at "millions of records" scale.

**Recommendation:** start with the baseline tier and profile representative runs. The repository has no benchmark establishing a safe record-count-per-vCPU ratio.

---

## 5. Network

- **Outbound CRM/Supabase/Ollama connectivity** — HTTPS to CRM and Supabase APIs, plus access to the configured Ollama endpoint. Inbound app access includes REST and WebSocket upgrades for `/ws/migrate` and `/ws/validate-stream`.
- **Connection pool:** the backend creates async HTTP clients for migration and file operations. Record migration is segmented by `ResumableRunner`; file transfer concurrency is bounded by the adapter. Network/proxy limits still need testing at the expected workload.
- **Reverse proxy / load balancer:** migration progress streams over a WebSocket. Configure proxy upgrades, keepalive, and timeout settings for the expected run length. A dropped connection stops the active run at a segment boundary; saved progress can be resumed if the SQLite run directory persists.
- **File API budgets:** the file estimator checks source and target budgets; some providers cannot expose their daily quota, in which case the estimate marks that side unverified. Rate limits/quota exhaustion pause file work with a resumable checkpoint. Do not assume the same precheck protects every ordinary record-write API.

---

## 6. Architectural limits hardware alone won't fix

These operational constraints affect scale regardless of instance size:

### 6.1 WebSocket execution and deployment topology
Migration execution is initiated and driven by a live WebSocket request; there is no separate worker queue. Unlike the older design, run state is checkpointed to SQLite and can be resumed after a connection/process interruption **when that state remains available**. Deployments with multiple backend replicas need a shared, durable run directory and compatible SQLite locking; a replica-local ephemeral filesystem breaks run discovery and recovery. A background worker/queue could further decouple long jobs from WebSocket lifetime, but is not required for the implemented resume path.

### 6.2 Checkpoint and scratch-disk sizing
Run checkpoints must be writable and have free space for each segment result; by default the runner refuses to send another segment when its disk-space check reports less than 200 MB free (`SURESHIFT_MIN_FREE_MB` overrides this), and the run can be resumed after space is freed. If the filesystem free-space query itself fails, this guard cannot enforce the threshold, so monitor the run volume independently. File migration stages downloads on local disk and can consume substantial scratch space until the transfer finishes. Provision and monitor both the run volume and system temp volume; do not assume file staging is bounded by concurrency alone.

---

## 7. Sizing summary by migration scale

| Scale | RAM | Scratch disk | Notes |
|---|---|---|---|
| Small pilot | 4–8 GB | Workload-dependent | Validate real record widths and file volume; persist all backend state |
| Medium/large objects | Load-test before sizing | Sum of validation, run, ID-map, and staged-file data | Increase memory based on peak RSS; monitor run/temp disks and CRM quotas |
| Multiple backend replicas | Workload-dependent | Shared durable state required | Local per-replica run files are insufficient for cross-replica resume/recovery |