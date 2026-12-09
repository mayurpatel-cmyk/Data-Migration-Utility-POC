# SureShift — Architecture

**Stack:** Angular 21 frontend + FastAPI backend + Supabase (auth, connection storage, history, report storage) + local Ollama embedding model (AI field mapping). Backend-local SQLite stores resumable runs, validation staging, cross-run ID mappings, and pending report uploads.

This document describes *how the system is built* — layering, contracts, data flow, and concurrency model. For feature inventory, CRM limitations, and the operational runbook, see `SureShift_Migration_Documentation.md`.

---

## 1. System Layers

```
┌─────────────────────────────────────────────────────────────────┐
│ Angular Frontend                                                 │
│  API-mapping_component   — CRM → CRM field mapping UI            │
│  data-validation_component — CSV upload → validation queue UI    │
│  default_component       — migration queue → /ws/migrate driver  │
│  DataTransferService      — in-memory handoff between the two    │
└───────────────────────────────┬───────────────────────────────────┘
                                 │ REST + WebSocket
┌────────────────────────────────▼───────────────────────────────────┐
│ FastAPI Routes                                                     │
│  metadata_routes.py    — object/field discovery, AI auto-map       │
│  validation_routes.py  — file upload, chunked validate (REST)      │
│  migration_routes.py   — migration/validation WebSockets, audit    │
│  run_routes.py         — run recovery and failed-row editing        │
│  file_migration_routes.py — file estimates, precheck, file runs     │
│  migration_history.py  — history, validation history, analytics     │
└──────┬──────────────────┬───────────────────┬──────────────────────┘
       │                  │                   │
┌──────▼──────┐   ┌───────▼────────┐   ┌──────▼───────────────┐
│ crm_service │   │ payload_builder │   │ validator_service     │
│ crm_metadata│   │  .py            │   │  → ValidatorFactory   │
│ crm_query   │   │ (CRM-agnostic   │   │  → {crm}_validator.py │
│  .py        │   │  record shaper) │   │  (pandas, per-CRM     │
│ (auth +     │   └────────┬────────┘   │  type/rule engine)    │
│  metadata + │            │            └───────────────────────┘
│  preview)   │            │
└──────┬──────┘            │
       │           ┌───────▼────────────────────────┐
       │           │ {crm}_migrator.py (per CRM)     │
       │           │  salesforce_migrator.py         │
       │           │  zoho_migrator.py                │
       │           │  zendesk_migrator.py              │
       │           │  hubspot_migrator.py               │
       │           │  salesforce_file_migrator.py        │
       │           │  (extract() / upload() contract)     │
       │           └───────┬────────────────────────────┘
       │                   │ httpx (async)
┌──────▼───────────────────▼─────────────────────────────────┐
│ External CRMs: Salesforce · Zoho · Zendesk · HubSpot          │
└─────────────────────────────────────────────────────────────┘

Supabase: crm_connections (OAuth creds), migration_history, validation_history, Storage (PDF/CSV reports)
Ollama (local): mxbai-embed-large — ai_services.py semantic field mapping
Local SQLite: resumable run checkpoints, per-session validation records, per-user ID maps
```

---

## 2. Core Abstractions

### 2.1 Migrator contract (`{crm}_migrator.py`)

Every migrator implements the same two-method shape, called uniformly from `migration_routes.py` regardless of target CRM:

```python
async def extract(client, creds, obj_name, query, mappings, send_log) -> list[dict]
async def upload(client, payload, op_mode, pass_name, options, send_log) -> tuple[
    total_success, total_error, total_skipped,
    all_success_data, all_error_data, all_skipped_data
]
```

- `extract()` pulls source records via the CRM's own query language (SOQL, COQL, Zendesk Search, HubSpot `filterGroups`) and flattens nested/list values to strings so the validator and payload builder can treat every record as a flat dict.
- `upload()` receives an already-built `payload` (see §2.3), chunks it per the target CRM's bulk-write limits, and — for `update`/`upsert` — resolves existing records before deciding create vs. update. This resolution step is CRM-specific and is the single biggest source of correctness bugs in the system (see §6.2).
- Update behavior is CRM-specific. Salesforce and Zoho implement `update` through upsert plus deletion of unmatched creates; HubSpot and Zendesk use update-specific API paths. Confirm matching and failure behavior in the target migrator rather than assuming one shared wire operation.

CSV-sourced jobs skip `extract()` entirely — `migration_routes.py` reads `job["sourceRecords"]` directly instead of calling a migrator.

### 2.2 Validator contract (`{crm}_validator.py` via `ValidatorFactory`)

```python
def validate(records, mappings, dedupe_key, target_rules, date_format="") -> {
    "stats": {"total", "valid", "invalid", "duplicates"},
    "validRecords": [...],
    "invalidRecords": [{"originalRow", "errors", "rowNumber"}]
}
```

`validator_service.py::process_validation_batch` is a thin gateway that resolves `target_crm` → `ValidatorFactory.get_validator()` → one of `SalesforceValidator` / `ZohoValidator` / `ZendeskValidator` / `HubspotValidator` / `BaseValidator` (fallback). Each is a pandas-vectorized rule engine keyed off the target CRM's field-type taxonomy (picklist, multiselect, currency/precision, date, boolean, email/URL, lookup-ID format, etc.), reading required/unique/length/picklist rules out of `target_rules[field]` (live CRM metadata) with `mapping.get(...)` as a fallback when metadata is thin.

Two historical mapping key conventions coexist throughout the validators and payload builder — `csvField`/`sfField` (CSV path) and `sourceField`/`targetField` (API-mapping path) — every consumer reads both (`mapping.get("targetField") or mapping.get("sfField")`, etc.) rather than normalizing at the boundary. This is a deliberate compatibility shim, not an oversight, but it means **any new mapping consumer must remember to check both key names** or it will silently see zero fields for one of the two migration paths.

### 2.3 PayloadBuilderService — the CRM-agnostic shaping layer

`payload_builder.py::build_payload(raw_records, mappings, options, target_crm)` is the single chokepoint every record passes through before hitting a migrator's `upload()`. Per mapping, per record, it:

1. Resolves the source value (`sourceField`/`csvField`, falling back to an already-transformed value under `targetField` if the validator renamed columns).
2. Sanitizes it — NaN → `None`, string-null tokens (`"nan"`/`"null"`/`"none"`/`"nat"`/`"<na>"`/`"undefined"`/`""`) → `None`, strips trailing `.0` on numeric-looking strings.
3. Coerces to the exact JSON type the target field expects (string/number/boolean/date), with CRM-specific quirks (Zoho wants strict int vs. float; Salesforce/Zoho dates as `YYYY-MM-DD` / ISO datetime).
4. Applies self-reference / cross-reference filtering (`skipSelfReferencing`, `onlySelfReferencing`, `excludeReferencesTo`, `onlyReferencesTo`) — this is what makes the two/three-pass dependency-safe migration in §4 possible.
5. Shapes the field into the target CRM's relationship format — Salesforce external-ID relationship payloads, Zoho external-ID lookups, Zendesk custom-object/custom-field payloads, and HubSpot association pseudo-fields (`__assoc__<object>`).

`_dedupe_target_fields()` and `dedupe_by_unique_key()` are defensive backstops: the first collapses two mapping rows that both target the same field (last-one-wins, matching how the per-record loop would behave anyway) so silent data loss at least gets logged; the second collapses duplicate key *values* within one batch before it reaches a bulk upsert endpoint, since Salesforce/HubSpot/Zoho/Zendesk bulk APIs don't guarantee deterministic behavior when two rows in the same call share a key.

---

## 3. Request/Data Flow

### 3.1 CRM → CRM (direct)

```
API-mapping_component.ts
  → GET /api/metadata/{crm}/objects, /fields/{object}   (crm_metadata_service.py)
  → POST /api/metadata/preview-filter                    (crm_query_service.py)
  → POST /api/metadata/ai-auto-map                        (ai_services.py, local embeddings)
  → user reviews/adjusts mapping, sets relationalExtIdField per lookup field
  → WS /ws/migrate  { mode:"start", queue:[...], authToken }
      enhancedMappings carries: sourceField, targetField, type, referenceTo,
      relationshipName, relationalExtIdField, parentObjectName
  → migration_routes.py: sort_jobs_by_dependency() → persistent RunStore → per job:
       source_migrator.extract() → PayloadBuilderService.build_payload() → target_migrator.upload()
  → ResumableRunner checkpoints each segment → audit_service.py generates PDF + CSVs
      → Supabase history row (or local pending-report spool while offline)
```

### 3.2 CSV → CRM

```
data-validation_component.ts
  → POST /api/python/extract-headers                     (validation_routes.py)
  → POST /api/python/validate  (chunked, 10k rows)        (validator_service.py)
  → addToQueue(): builds validationQueue[].mappings = cleanMappings
      (csvField, sfField, type, relationalExtIdField, referenceTo,
       relationshipName, parentObjectName — see §6.1 for what this used to drop)
  → routeToMigration(): DataTransferService.setValidatedData(validJobs)
  → Angular router → /data-import → default_component.ts

default_component.ts
  → DataTransferService.getValidatedData() on init
  → rebuilds migrationQueue[].mappings from the incoming job.mappings
      (must carry referenceTo/relationshipName/relationalExtIdField through —
       see §6.1; this hop is the second place that data used to get dropped)
  → user can add more objects via queueAnotherObject() / goToReview()
      (these two paths spread ...mapping + attach type/referenceTo/relationshipName
       from live field metadata — this is the reference implementation the
       DataTransferService ingestion path should mirror)
  → WS /ws/migrate  { queue: migrationQueue, sourceCrmId: "csv", sourceRecords: [...] }
  → migration_routes.py: source_crm == "csv" branch reads job["sourceRecords"]
       directly instead of calling a migrator's extract()
```

The CSV path re-derives `type`/`referenceTo`/`relationshipName` from live target-CRM field metadata at *each* hop (`addToQueue`, `queueAnotherObject`, `goToReview`) rather than trusting a previously-attached value, because the mapping object is mutated in place through several UI states (`onSfFieldChange`, `selectParentField`, `clearMapping`) and metadata is the only source of truth that's always current.

---

## 4. Dependency-Ordered Multi-Object Migration

`migration_routes.py::sort_jobs_by_dependency()` performs a DFS topological sort over the job queue, using each job's `mappings[].referenceTo` to build an edge list (`m.get("type") == "reference" and m.get("referenceTo")`). Three execution shapes fall out of this:

- **No self/cross reference on this object** → single pass, straight insert/update/upsert.
- **Self-reference** (e.g. `Account.ParentId → Account`) → two passes per job: Pass 1 inserts with `skipSelfReferencing=True` (self-ref field omitted), Pass 2 re-upserts the same records with `onlySelfReferencing=True` to backfill the self-referencing field now that every row has an ID.
- **Circular cross-object reference** (A references B, B references A) → the DFS detects the back-edge, marks it `deferReferencesTo`, and appends a synthetic `isPass3Patch` job that runs *after* every other job, upserting only the deferred reference field via `onlyReferencesTo`.

This mechanism depends on `referenceTo` surviving on every mapping that reaches `migration_routes.py`. The CSV pipeline now preserves mapping metadata as described in §6.1. `IdMappingService` also persists source-ID → target-ID pairs so a later object/run can resolve references to parents already migrated with SureShift.

---

## 5. Per-CRM Concurrency & Matching Model

| CRM | Chunk size | Concurrency | Update/Upsert existing-record match |
|---|---|---|---|
| Salesforce | Job-configurable batch size; bulk and REST paths | Bounded by migrator implementation; bulk jobs are polled | Bulk upsert with configured external-ID field |
| Zoho | 100 records/call | CRM-specific rate handling | Native upsert with `duplicate_check_fields` |
| HubSpot | 100 records/call | Bounded request concurrency and retry handling | Native batch upsert with `idProperty` |
| Zendesk | Up to 100 records/call | Object-specific batching and retry handling | Native create-or-update where available; client-side match/split for selected objects |

Request limits and matching behavior vary by CRM and object; verify the selected migrator path before assuming atomicity or throughput.

---

## 6. Known Architectural Risk Areas (and what's been fixed)

### 6.1 Mapping metadata attrition across the CSV pipeline (fixed)

The CSV path passes mapping objects through three components (`data-validation_component` → `DataTransferService` → `default_component`) before they reach `migration_routes.py`. Two of those hops previously rebuilt the mapping object from a narrower field list, dropping `relationalExtIdField`, `referenceTo`, `relationshipName`, and `parentObjectName` — which silently broke:
- `PayloadBuilderService.build_payload()`'s relationship-wrapping (records got sent as raw values instead of `{relationshipName: {relationalExtIdField: value}}`)
- `sort_jobs_by_dependency()`'s self/cross-reference detection (§4), since it keys off `referenceTo`

Both hops now carry the full mapping shape through, matching what `queueAnotherObject()`/`goToReview()` already did correctly in `default_component.ts`.

### 6.2 Zendesk manual-upsert used an eventually-consistent lookup (fixed for organizations)

`process_manual_upsert_chunk()` matched existing organizations by `external_id` via `/api/v2/search.json`, which is backed by Zendesk's asynchronous search index (documented indexing lag of seconds to minutes under load). Because chunks run concurrently, an org created in an earlier chunk of the *same* run frequently wasn't searchable yet when a later chunk looked it up — the match failed, the record fell into `create_records` instead of `update_records`, and Zendesk created a duplicate org with the same `external_id`.

Fixed by switching organizations to `GET /api/v2/organizations/show_many.json?external_ids=...`, which reads the primary table via its unique `external_id` index — no propagation lag. Tickets and other manually-split object types still use the Search API fallback, since Zendesk doesn't expose an equivalent `show_many` for them; this remains a latent risk for any standard object other than organizations/users that ever needs `needs_manual_upsert_split`.

### 6.3 Remaining known gaps (not yet addressed)

- **`crm_metadata_service.py` never populates `relationshipName`** for any CRM (always `None`/absent). `payload_builder.py` falls back to deriving it from field-name convention (`Id` suffix stripped, `__c` → `__r`), which is Salesforce-specific and silently wrong for non-conventionally-named relationship fields on Salesforce, and a no-op for Zoho (which doesn't need `relationshipName` — it wraps by field name directly).
- **Migrated-parent query expansion is source-limited.** `{{MIGRATED:<Object>}}` currently expands for Salesforce SOQL and supported Zendesk search objects only; it is not a general parent-scope query feature for Zoho or HubSpot.
- **HubSpot associations are implemented through `__assoc__<object>` pseudo-fields** for the standard associations exposed by `hubspot_associations.py`. They use the Associations API rather than object properties; do not assume custom association types are included in the standard pseudo-field list.
- **Two mapping key conventions (`csvField`/`sfField` vs. `sourceField`/`targetField`) are read defensively everywhere** rather than normalized once at ingestion. Functionally safe today because every consumer checks both, but it's an easy trap for new code that only checks one.

---

## 7. Auth & Token Refresh Pattern

Every outbound CRM call follows the same shape: try the stored `access_token`; on `401`, call `CrmService.refresh_crm_token(user_id, crm_type, role)` once (source and target connections refresh independently — a migration can be mid-flight refreshing target while source stays valid), retry once, then propagate the error if the retry also fails. This pattern is duplicated per-migrator/per-metadata-service rather than centralized in an HTTP client wrapper (`salesforce_file_migrator.py::_authed_request` is the one exception that factors it into a helper) — a candidate refactor if a 5th CRM is added.

---

## 8. Extending the System (adding another CRM)

The required integration points depend on which capabilities the new CRM should support. At minimum, add:

| File | What to add |
|---|---|
| `crm_service.py::refresh_crm_token` | New `elif crm == "newcrm":` branch |
| `crm_metadata_service.py` | `fetch_<newcrm>_objects` / `fetch_<newcrm>_fields` — populate `referenceTo`/relationship metadata where the CRM exposes it |
| `crm_query_service.py` | `execute_<newcrm>_query` |
| `payload_builder.py` | New `elif target_crm == "newcrm":` formatting branch |
| `migrators/<newcrm>_migrator.py` | New class implementing the `extract()`/`upload()` contract (§2.1) — prefer the target CRM's native upsert-by-external-id endpoint over client-side search-based matching (§6.2) |
| `validators/<newcrm>_validator.py` | New class implementing the `validate()` contract (§2.2), registered in `validator_factory.py` |
| `migration_routes.py::MIGRATORS` | Register the new migrator instance |
| `metadata_routes.py::restricted_targets` | Add the new CRM's system-field names so AI auto-map doesn't offer them |
| Angular connection component | New "Connect" card + OAuth redirect handling |
| `file_adapters/` + `registry.py` | Add an adapter if linked file/attachment migration is supported |
| `crm_picklist_sync_service.py` | Add a provider if target picklist synchronization is supported |
| `time_filter_service.py` | Add a date-range builder if CRM query time filters are supported |
| `org_identity.py` / `run_access.py` | Add stable tenant identity handling if resumable runs should support org validation and same-org recovery |

---

## 9. Persistent runs, recovery, file migration, and reporting

### 9.1 Run checkpoints (`store.py`, `resumable_runner.py`)

Each migration run has a per-user SQLite database beneath `SureShift_staging_databases/runs` by default (override with `SURESHIFT_RUNS_DIR`). `RunStore` records the run configuration and metadata, frozen source rows, reference values needed to re-link child rows, per-job/pass/row states, result IDs/errors, edits, and file checkpoints. Each segment's outcome is persisted before the next segment proceeds. `SURESHIFT_MIN_FREE_MB` sets the disk-space guard threshold (default 200 MB).

`/ws/migrate` accepts four lifecycle modes:

- **`start`** creates a run and returns its `runId`.
- **`resume`** continues unsettled work from the same run DB and frozen source data; it does not re-extract frozen jobs.
- **`retry_failed`** creates a child run from a completed run and retries failed rows (or only rows already queued from the recovery panel).
- **`restart`** starts from the saved configuration and supersedes the parent after confirmation; it may create duplicates.

The REST run API supports listing owned/recoverable runs, summaries, failure groups, queued rows, row edits, requeue/discard, mass field updates, and cancellation. Access to a colleague's run is limited to users currently connected to the same CRM org pair. Org identity is checked again before resume/retry/restart; a different org connection is rejected. A disconnected browser does not erase the server-side checkpoint.

### 9.2 File/attachment adapter pipeline

`CrossCrmFileMigrator` uses registered source/target adapters for Salesforce, Zoho, Zendesk, and HubSpot. `FileMigrationEstimator` checks API budgets independently on both CRM sides and calculates a safe reduced record scope when the full transfer exceeds the configured safety threshold. The run store records copied file IDs, so resume skips completed files. Bulk ZIP is available only Salesforce-to-Salesforce; other pairs use REST. Constraints are adapter-specific (for example Zendesk files attach to tickets only, and the target CRM imposes its own file size and OAuth-scope requirements).

The separate REST API can estimate a supplied parent-ID batch, precheck files for a source query/time filter, and run a full/limited/cancelled file transfer. File/attachment failures are reported separately from record results and are eligible for retry.

### 9.3 Parent scoping, picklists, and reporting

- **Parent scope:** `ParentScopeService` expands `{{MIGRATED:<Object>}}` query tokens by reading the persistent `IdMappingService` source-ID → target-ID map. It enables child queries after a parent was migrated in an earlier run through SureShift, when the same CRM org pair is in use.
- **Picklists:** Salesforce-to-Salesforce values use `PicklistSyncService`; other CRM combinations and CSV imports use `MultiCrmPicklistSyncService`. `/api/metadata/picklist-analyze` previews CSV values missing in the target without writing. Salesforce target values are also checked before record submission.
- **Time filters:** `time_filter_service.py` translates inclusive date ranges for Salesforce, Zoho, Zendesk, and HubSpot; range boundaries account for the user's UTC offset where the CRM API expects absolute instants. Relative-date filtering is not supported.
- **History and analytics:** migration and validation history are fetched in pages and can be filtered by CRM, object, and date. The analytics service aggregates totals, object/pathway breakdowns, trends, validation rates, and top errors. Audit reports use Supabase Storage; pending report uploads are spooled locally and can be synced later.
- **Maintenance:** validation staging files are swept hourly after seven days. The local run database and ID-map directories should be kept on persistent storage; do not assume they are automatically age-pruned.