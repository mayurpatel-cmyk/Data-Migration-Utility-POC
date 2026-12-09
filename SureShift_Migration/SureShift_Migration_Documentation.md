# SureShift — CRM Migration Documentation & User Manual

**Scope:** Salesforce ⇄ Zoho ⇄ Zendesk ⇄ HubSpot data migration, powered by the SureShift platform (Angular frontend + FastAPI backend).

---

## 1. Feature & Component Inventory

### 1.1 Extracted Features

| Feature | Description | Where it lives |
|---|---|---|
| Multi-CRM OAuth Connect | PKCE OAuth2 for Salesforce; OAuth2 for Zoho, Zendesk, and HubSpot. The connection UI manages a source and target slot; connecting a different CRM to a slot replaces the existing connection in that slot. | `crm_routes.py` |
| Silent Token Refresh | Every metadata/query/migration call transparently retries once on `401` after exchanging the stored `refresh_token`. | `crm_service.py::refresh_crm_token` |
| Dynamic Object & Field Discovery | Pulls live object/field schemas from the connected CRM instead of a static schema file. | `metadata_routes.py`, `crm_metadata_service.py` |
| Hybrid AI Field Auto-Mapping | Scores exact names, business concepts, lexical/semantic similarity, field types, picklist overlap, and role names; returns auto-mappings, suggestions, and unmapped required fields. Ollama embeddings are local; optional LLM reranking is controlled by `OLLAMA_RERANK_MODEL`. | `metadata_routes.py`, `ai_services.py` |
| Preview / Query Filter | Lets a user run a scoped query (SOQL, COQL, Zendesk search syntax, or a HubSpot filter JSON) against the source CRM before committing to a full migration. | `crm_query_service.py` |
| Query scope and time range | Date-range filters are translated per CRM. `{{MIGRATED:<Object>}}` query tokens scope child records to parents already migrated by SureShift, using its persistent source-to-target ID map. | `time_filter_service.py`, `parent_scope_service.py`, `id_mapping_service.py` |
| Chunked validation and validation history | CSV/XLSX REST validation is processed in 10,000-row chunks. Live CRM validation streams in 1,000-row chunks to per-session SQLite staging, supports revalidation, and persists validation history/reports. | `validation_routes.py`, `migration_routes.py`, `audit_service.py` |
| Payload Builder | Normalizes mapped records into the exact wire format each target CRM expects (Salesforce relationship lookups, Zoho external-ID wrapping, Zendesk custom object/field split, HubSpot property flattening). | `payload_builder.py` |
| Dedupe Guard | Before an upsert/update batch goes out, collapses duplicate unique-key rows within the same batch (last-row-wins) so bulk APIs don't behave non-deterministically. | `payload_builder.py::dedupe_by_unique_key` |
| Dependency-Ordered and cross-run relationship migration | Orders queued jobs by references and patches self/circular references in later passes. A persistent per-user, per-org-pair ID map also resolves references when parent and child objects are migrated in separate runs. | `migration_routes.py`, `id_mapping_service.py` |
| CRM-specific Update semantics | Salesforce and Zoho use upsert plus delete/revert for unmatched rows; HubSpot and Zendesk use their update-specific API paths. Update does not intentionally insert unmatched rows. | `salesforce_migrator.py`, `zoho_migrator.py`, `hubspot_migrator.py`, `zendesk_migrator.py` |
| Picklist synchronization and analysis | Adds source/CSV values to supported target picklists when enabled; the CSV analysis endpoint previews missing values without writing. Salesforce target values are also checked before record writes. | `picklist_sync_service.py`, `crm_picklist_sync_service.py`, `metadata_routes.py` |
| HubSpot associations | Exposes standard associations as `__assoc__<object>` pseudo-fields. Associations can be read from HubSpot sources and written after target records are created; custom-object associations are not listed in the standard pseudo-field matrix. | `hubspot_associations.py`, `hubspot_migrator.py`, `crm_metadata_service.py` |
| Resumable migration runs | Saves extracted source rows and per-segment results in SQLite before/after writes. Resume continues from checkpoints without re-extracting; cancel, retry-failed, and restart are distinct run modes. | `store.py`, `resumable_runner.py`, `migration_routes.py` |
| Failed-row recovery | Browse failure groups, edit or bulk-correct records, requeue selected/all matching failures, discard queued rows, and retry. Org identity checks prevent resuming against a different CRM org; same-org colleagues can recover runs. | `run_routes.py`, `run_access.py`, `migration_routes.py` |
| Cross-CRM file and attachment migration | Adapters are registered for Salesforce, Zoho, Zendesk, and HubSpot. Supports object-linked files where each CRM adapter allows them; estimates source/target API budgets, selects a safe scope, and checkpoints completed file IDs. Bulk ZIP is available only Salesforce-to-Salesforce. | `file_migration_routes.py`, `file_adapters/`, `cross_crm_file_migrator.py` |
| Audit reports, history, and analytics | Saves PDF/CSV reports to Supabase Storage and migration/validation rows to history. Pending reports spool locally during Supabase outages. History filters and dashboard analytics aggregate paged data. | `audit_service.py`, `migration_history.py`, `analytics_service.py` |
| Operational maintenance | Hourly sweep removes validation staging databases older than seven days; a daily Supabase network probe is configurable and logged. | `staging_cleanup_service.py`, `network_probe_service.py`, `main.py` |

### 1.2 Component Mapping

| SureShift Concept | Salesforce | Zoho CRM | Zendesk | HubSpot |
|---|---|---|---|---|
| Record container | sObject (`Account`, custom `__c` objects) | Module (`Leads`, `Deals`) | Standard resource (`tickets`, `users`) or Custom Object | Object (`contacts`, `deals`, custom objects) |
| Unique/External ID field | External ID field (must be marked as such in Setup) | Any field + `duplicate_check_fields` | `external_id` | `idProperty` on upsert |
| Relationship/Lookup | Reference field (`AccountId`) + relationship lookup payload | Lookup field wrapped with the related record's external ID | Custom-object fields; lookup resolution is limited | Association API using `__assoc__<object>` pseudo-fields |
| Bulk write mechanism | Salesforce bulk/REST adapter paths (implementation-specific) | REST batch upsert (100 rows/call) | Zendesk object-specific write APIs | HubSpot batch upsert/create (100 rows/call) |
| Query language | SOQL | COQL | Search API query string / custom object filter | Search API `filterGroups` JSON |

---

## 2. CRM Limitations & System Constraints

### 2.1 Known Technical Limitations

| CRM | Limit | Enforced where |
|---|---|---|
| Zoho | COQL queries capped at 200 records/request | `crm_query_service.py`, `zoho_migrator.py` clamp `limit` to 200 |
| Zoho | Bulk upsert batch size: 100 records | `zoho_migrator.py::chunk_dataset(..., 100)` |
| HubSpot | Batch upsert/create: 100 records/call | `hubspot_migrator.py::chunk_dataset(..., 100)` |
| HubSpot | Property list capped at 100 in search payloads | `hubspot_migrator.py` (`properties[:100]`) |
| Zendesk | Rate-limited; `429` responses may carry `Retry-After` | Zendesk retry logic in `zendesk_migrator.py` |
| Salesforce | 25 MiB inline threshold; larger files use multipart up to a 2 GiB ceiling | `salesforce_file_migrator.py::MAX_INLINE_BYTES`, `MAX_MULTIPART_BYTES` |
| Zoho | 20 MiB per attachment upload | `file_adapters/zoho_adapter.py::MAX_UPLOAD_BYTES` |
| Zendesk | 50 MiB per attachment upload; supported on tickets | `file_adapters/zendesk_adapter.py::MAX_UPLOAD_BYTES` |
| HubSpot | 300 MiB per file upload; file migration requires file scopes | `file_adapters/hubspot_adapter.py::MAX_UPLOAD_BYTES` |
| Salesforce | Bulk API job batches default to 5,000 records | `salesforce_migrator.py::chunk_dataset` |
| All CRMs | AI auto-mapping excludes `id`/`reference`-typed fields and known system fields (`createddate`, `hs_object_id`, `$state`, etc.) from consideration | `metadata_routes.py::restricted_targets` |

### 2.2 Functional Gaps (require manual/custom handling)

- **HubSpot associations are supported for the standard associations exposed as pseudo-fields** (`__assoc__contacts`, `__assoc__companies`, `__assoc__deals`, `__assoc__tickets`). Do not assume arbitrary/custom association types are discoverable through these pseudo-fields.
- **File migration is CRM-pair and object constrained.** All four CRM adapters are registered, but Zendesk attachments are ticket-only; Salesforce, Zoho, and HubSpot each have their own supported linked-file semantics and upload limits. The file adapter may report unsupported object types as skipped.
- **Zendesk custom object relationships** are flattened into custom-object fields rather than resolved as universal native lookups; verify custom-object relationship semantics for the chosen mapping.
- **No bidirectional sync** — SureShift performs one-directional, one-time (or repeatable-on-demand) migrations, not continuous sync.

### 2.3 Data Constraints

- **External ID / dedupe key is mandatory for Update and Upsert modes** on target paths that require keyed matching. Configure the target field in the mapping UI; the migrator reports rows instead of guessing when no match key is available.
- **Duplicate keys within one upload are deduped pre-flight** (`payload_builder.py::dedupe_by_unique_key`) — only the last occurrence per key value is sent; earlier ones are reported with `Target_SkipReason`, not silently dropped.
- **Type coercion is opinionated, not configurable per-run:** empty-ish strings (`"nan"`, `"null"`, `"none"`, `"nat"`, `"<na>"`, `"undefined"`, `""`) are normalized to `None`; trailing `.0` on numeric-looking strings is stripped; dates are parsed via `pandas.to_datetime` with `errors='coerce'`.

---

## 3. Step-by-Step CRM Migration Manual

### 3.1 Pre-Migration Prerequisites

1. **Connect both CRM slots.** Under *Connections*, authorize a `source` and a `target` CRM. Salesforce connections additionally require choosing Production vs. Sandbox before the OAuth redirect.
2. **Mark your External ID field** in the target CRM's setup if you intend to run Update or Upsert (Salesforce: mark the custom field as "External ID"; Zoho/HubSpot/Zendesk: any indexable unique field works).
3. **Clean source data** — the validator will catch type mismatches and missing required fields, but it won't fix them for you. Run a dry validation pass first.
4. **Confirm object dependency order** for multi-object migrations (e.g., migrate `Account` before `Contact` if `Contact.AccountId` is mapped) — the dependency sorter (§1.1) handles this automatically from your field mappings, but it's worth sanity-checking the generated execution order in the job queue before running.

### 3.2 Step-by-Step Migration Process

**Step 1 — Data Extraction & Transformation**
- CRM → CRM: SureShift extracts directly via each CRM's query API (SOQL/COQL/Search/filter JSON) — no manual export step needed.
- File → CRM: Upload CSV/XLSX. Headers are extracted instantly (`POST /api/python/extract-headers`) so you can build field mappings before committing to a full validation pass.

**Step 2 — Data Import & Mapping**
1. Select source and target objects.
2. Run **AI Auto-Map** (`POST /api/metadata/ai-auto-map`) to get an initial field-mapping suggestion — review and adjust confidence-flagged fields manually; anything under the heuristic thresholds is routed to the local embedding model and returned with a similarity-based confidence score.
3. For reference/lookup fields, set the **relational external ID field** (which field on the *related* object should be used to resolve the lookup) — this is required for relationship mapping to work on Salesforce and Zoho.
4. Standard objects before custom objects, and parent objects before objects that reference them — enforced automatically by the dependency sort, but confirm the generated pass order matches your expectations.
5. To migrate children of parents completed in an earlier run, use a supported query with `{{MIGRATED:<ParentObject>}}` (Salesforce example: `WHERE AccountId IN ({{MIGRATED:Account}})`; Zendesk example: `organization_id:{{MIGRATED:organizations}}`). This uses SureShift's local ID map and requires the same source/target CRM org pair.

**Step 3 — Validation & Verification**
- Run validation (`POST /api/python/validate` for file uploads, or the `/ws/validate-stream` websocket for CRM-to-CRM). Records are split into `validRecords` / `invalidRecords` with per-row error messages and staged to a session-scoped SQLite file.
- Fix flagged rows in the UI and **re-validate** (`isRevalidation: true` over the same websocket, same `sessionId`) rather than re-uploading the whole file.
- Before cutover, spot-check record counts: `total = valid + invalid`, and cross-reference `duplicates` reported by the dedupe pass.
- For eligible picklist mappings, choose **Sync Picklist Values** to create missing values before record writes. CSV uploads can preview missing values using picklist analysis; this is a dry run and does not change the target.

### 3.3 Cutover Strategy

1. **Freeze source-side writes** if possible for the duration of the run — SureShift does not currently track incremental changes made during migration.
2. Run the full migration queue in **Insert** mode for a first-time load, or **Upsert** for iterative syncs.
3. Review the generated **audit report** (PDF summary + success/error CSVs, linked from Migration History) before declaring cutover complete.
4. For any rows in the error CSV, decide: re-run just those rows after a fix, or accept the gap and document it.
5. Only after error-rate is acceptable, cut users over to the target CRM.

### 3.4 File and attachment migration

1. Enable attachments/files on the relevant object job. The adapter only migrates files for supported source/target objects (for example, Zendesk attachments are ticket-only).
2. Review the file API-budget estimate/precheck. It checks source download and target upload budgets separately and can recommend a safe reduced record scope if the full set does not fit.
3. Bulk ZIP is available only for Salesforce → Salesforce. Other configured CRM pairs use REST; size limits and required OAuth scopes differ per adapter.
4. File checkpoints are saved with the run. Resume skips successfully copied file IDs; failed files are shown separately and can be retried.

### 3.5 Recovering an interrupted run

- Save the `runId` returned when `/ws/migrate` starts. The run database stores frozen source data and per-segment results; reconnecting the browser does not create a new run.
- Choose **Resume** after a connection loss, cancellation, quota pause, or recoverable service issue. Resume uses the stored source rows rather than querying the source again.
- On a completed run, use **Retry failed** to retry only failed rows. Correct the values or bulk update a repeated error group in the recovery panel, then queue those rows.
- Use **Restart** only to intentionally replay the saved configuration from the beginning. It can duplicate rows already created and requires duplicate acknowledgment.
- Recovery is restricted to the same CRM organization pair. Keep the backend run SQLite directory on persistent storage.

---

## 4. Extending the System

### 4.1 Integration points for another CRM

The required integration points depend on the capabilities being added. For a record-migration integration, review:

| File | What to add |
|---|---|
| `crm_routes.py` | OAuth login/callback pair, following the existing `SF_CLIENT_ID`/`ZOHO_CLIENT_ID` env var pattern |
| `crm_service.py::refresh_crm_token` | New `elif crm == "newcrm":` branch |
| `crm_metadata_service.py` | `fetch_<newcrm>_objects` / `fetch_<newcrm>_fields` |
| `crm_query_service.py` | `execute_<newcrm>_query` |
| `payload_builder.py` | New `elif target_crm == "newcrm":` formatting branch |
| `migrators/<newcrm>_migrator.py` | New migrator class implementing `extract()` / `upload()` |
| `migration_routes.py::MIGRATORS` | Register the new migrator instance |
| `metadata_routes.py::restricted_targets` | Add the new CRM's system-field names |
| Angular `connection.component` | New "Connect" card + OAuth redirect handling |
| `file_adapters/` + `registry.py` | Add an adapter if linked file/attachment migration is supported |
| `crm_picklist_sync_service.py` | Add a provider if target picklist synchronization is supported |
| `time_filter_service.py` | Add a date-range builder if CRM query time filters are supported |
| `org_identity.py` / `run_access.py` | Add stable tenant identity handling if resumable-run organization checks are supported |

### 4.2 Implemented safeguards to preserve

- Outbound HTTP clients verify TLS certificates by default. `DISABLE_SSL_VERIFY` is accepted only in local/development environments.
- Audit requests use request-scoped PostgREST authorization rather than mutating the shared Supabase client's auth session.
- Validation session IDs are checked against the generated character set before they are used in staging paths.
- The Angular auth interceptor attaches bearer tokens only to requests whose URL starts with the configured backend API origin.
- Migration-run resume checks the current source/target organization identity against the identity stored with the run.

---

## 5. Troubleshooting & Rollback Plan

### 5.0 Run recovery and retry

- Every migration run receives a `runId` and stores its queue, frozen extracted rows, and per-segment outcomes in a local SQLite checkpoint. Keep the run database directory persistent across backend restarts.
- Use **Resume** after a dropped socket, service interruption, API quota pause, or cancellation. Resume continues unsettled work; it does not re-extract already-frozen source records.
- Use **Retry failed** after a completed run to create a child run for failed rows, or use the recovery panel to correct fields and requeue selected failures. Corrected values are persisted with editor/timestamp information.
- Use **Restart** only when a new full execution is intended. It can create duplicates; the UI requires acknowledgment for this case. Resume/retry/restart verify the current source/target org against the run metadata.
- A run created by a colleague can be recovered only when the caller is connected to the same org pair. The browser connection is not the checkpoint: the local SQLite run store is.

### 5.0.1 Picklists and target permissions

- Enable **Sync Picklist Values** on supported mappings to create missing values before record writes. CSV uploads automatically offer this synchronization for eligible mapped picklists. The analysis route is read-only.
- If a Salesforce picklist value is unknown while synchronization is off, affected rows are rejected before they are sent; other rows continue. Confirm the value is active and the connected user has the required metadata permissions.
- Mapping a non-writable target field fails the job before upload. Remove the mapping or reconnect with a user that has appropriate field-level permissions.

### 5.1 Common Errors

| Error | Cause | Resolution |
|---|---|---|
| `401` from CRM mid-migration, migration continues | Expected — silent refresh kicked in | No action; check logs only if it recurs more than once per session |
| `"[<field>] is not marked as an External ID..."` (Salesforce) | Chosen `targetExtIdField` isn't flagged as External ID / indexed in Salesforce Setup | Mark the field as External ID in Salesforce Object Manager, or pick a different field |
| `"No unique/external ID field configured -- cannot match existing records for UPDATE."` | Update/Upsert mode selected with no dedupe key set | Set `targetExtIdField` in the mapping UI before running |
| Zoho `429` during upload | Zoho API rate limit | Adapter applies exponential backoff; if persistent, reduce run size and resume after the rate limit clears |
| `"Skipped: missing required '<field>' value"` (HubSpot) | Row missing the configured dedupe key | Backfill the key in source data, or switch to Insert mode if these should be new records |
| `"Staging session expired."` on re-validation | SQLite staging file for that `sessionId` no longer exists | Re-upload and re-validate from scratch — staging files aren't retained indefinitely |
| `Invalid session ID.` (`400`) on audit download | Malformed/tampered `session_id` | Use the session ID exactly as returned by the validation step; don't hand-construct it |

### 5.2 Rollback Procedure

Salesforce/Zoho **Update-mode auto-revert** (§1.1) handles accidental creates from their upsert-based update path. HubSpot and Zendesk use update-specific API paths; confirm behavior and reports for the selected CRM adapter.

For everything else:

1. **Stop the migration** — close the `/ws/migrate` connection; in-flight batches complete, queued batches do not start.
2. **Identify affected records** from the audit report's success CSV — every successful row carries the target CRM's `Target_Id`. For resumable runs, inspect the run summary and failure/queued lists before restarting.
3. **Bulk-delete via the target CRM's own bulk API**, using the `Target_Id` list from the success CSV (Salesforce Bulk API delete job, Zoho bulk delete, HubSpot batch archive, Zendesk bulk delete — same APIs SureShift itself uses internally for revert, see `_delete_records`/`_archive_records` in each migrator).
4. **Re-open the source system** for writes if it was frozen for cutover.
5. **Re-run validation** on the corrected data before attempting the migration again.
6. **Do not re-run in Insert mode** against a partially-migrated target without switching to Upsert first — Insert has no duplicate protection beyond what the target CRM itself enforces.

---
