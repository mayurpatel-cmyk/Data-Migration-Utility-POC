# SureShift — Glossary

Terms as used *in this codebase*, not general CRM-industry definitions where the two differ. Organized by topic. See `ARCHITECTURE.md` for how these fit together and `API.md` for where each shows up in a request/response.

---

## Migration modes

**`op_mode`**
The mode the user picked in the UI: `insert`, `update`, `upsert`, or `delete`. This is what every migrator function receives as its `op_mode` parameter.

**`wire_op_mode`**
What actually gets sent to the target CRM's API. Update semantics are CRM-specific: Salesforce and Zoho implement `update` with an upsert followed by auto-revert of records the CRM created instead of matched; HubSpot and Zendesk use their update-specific paths. Do not assume every adapter sends the same wire operation.

**Update-mode auto-revert**
Salesforce/Zoho safeguard for `update` mode: since those paths use an upsert, a row with no matching external ID may be created by the CRM. The migrator tracks such IDs and deletes them after the batch, reporting the row as skipped rather than as an update success. HubSpot and Zendesk use update-specific behavior instead of this upsert/revert mechanism.

**Insert / Update / Upsert / Delete** (as concepts, not just modes)
- **Insert**: always creates. No existing-record matching happens.
- **Update**: only touches records that already exist (matched by the configured key or record ID, according to the CRM adapter); unmatched rows are not intentionally inserted. Salesforce/Zoho use auto-revert to enforce this invariant.
- **Upsert**: creates or updates, whichever matches. This is the mode multi-pass reference resolution (below) always uses internally, regardless of what the user picked for the main pass.
- **Delete**: payload is trimmed down to just the `Id`/`id` field before sending — see `PayloadBuilderService.build_payload`'s delete-mode branch.

**Run / `runId`**
A durable migration execution record. The backend creates a local SQLite database per run and returns its `runId` as the websocket starts. The browser connection streams progress, but the run database is the checkpoint and source of truth for resuming.

**Resume**
Continue an interrupted or cancelled run from the saved checkpoint. Already-frozen source records are reused, and settled rows/segments are not sent again. Resume can optionally include failed rows when explicitly requested.

**Retry failed**
Create a child run from a completed run and re-send failed rows only (or rows already queued in the recovery panel). The parent run remains as its own audit/history entry.

**Restart**
Create a fresh run using saved configuration. This repeats successful work and can create duplicates; the UI requires explicit duplicate acknowledgment in the applicable flow.

**Run recovery panel**
UI for viewing failures and blocked rows, editing values, bulk updating matching errors, requeueing/discarding selected rows, and resuming/retrying. Access to a colleague's run requires matching current CRM organization identity.

---

## Reference / relationship fields

**External ID / dedupe key**
The field used to match an incoming row against an existing target-CRM record for `update`/`upsert`. Called `targetExtIdField` or `dedupeKey` depending on which part of the codebase you're in (same concept, two names — see "Two mapping key conventions" in `API.md`). **Mandatory** for update/upsert — every migrator short-circuits the whole batch with zero network calls if it's missing, rather than guessing.

**`referenceTo`**
On a target field's metadata: which object(s) a lookup/reference field points to (e.g. `Contact.AccountId.referenceTo == ["Account"]`). This is what `sort_jobs_by_dependency()` reads to figure out migration order — a mapping with no `referenceTo` is invisible to the dependency sorter even if it's genuinely a lookup field.

**`relationshipName`**
Salesforce-specific: the relationship name used to traverse a lookup in a nested-object payload (e.g. `AccountId` ↔ `Account__r`). Only used when building a payload that resolves a lookup by *external ID* rather than by CRM record ID — see `relationalExtIdField` below. The metadata service does not currently populate this consistently, so `payload_builder.py` may derive it from a conventional field name; verify custom relationship names before large migrations.

**`relationalExtIdField`**
Per-mapping: which field on the *related* object should be used to resolve a lookup, when you don't have the related record's CRM-native ID (e.g. linking a Contact to an Account by the Account's own external ID, not its Salesforce Id). If this is unset, the field is sent as a plain value instead of a relationship lookup — a very easy way to silently break reference-field migrations if this gets dropped anywhere in the pipeline (see `ARCHITECTURE.md` §6.1 for a case where it was).

**`parentObjectName`**
Which object `relationalExtIdField` is a field *on* — i.e. the resolved value of `referenceTo[0]` for a given mapping, cached once so the UI can fetch that object's fields for the "pick a relational ext ID field" dropdown.

**Self-reference**
A lookup field where `referenceTo` includes the *same* object currently being migrated (e.g. `Account.ParentId → Account`). Requires two passes (see below) because you can't set a record's parent to another record that doesn't have an ID yet.

**Cross-reference / circular reference**
Two different objects in the same migration queue that reference each other (A→B and B→A). Handled with a deferred third pass (see Pass 1/2/3 below) since neither object can be fully inserted first.

**Pass 1 / Pass 2 / Pass 3**
The multi-pass execution shapes `migration_routes.py` builds for reference-heavy jobs:
- **Pass 1**: insert/update/upsert with the self-referencing field *omitted* (`skipSelfReferencing=True`).
- **Pass 2**: re-upsert the same records with *only* the self-referencing field populated (`onlySelfReferencing=True`), now that every row has an ID from Pass 1.
- **Pass 3** (`isPass3Patch`): a synthetic job appended after every other job in the queue, upserting only the fields that reference an object involved in a circular dependency (`onlyReferencesTo`).

---

## Data pipeline

**Mapping** / **mapping row**
One `{source field} → {target field}` pairing, plus its metadata (type, reference info, validation rules). Two different shapes exist for historical reasons — see "Two mapping key conventions" in `API.md`.

**`cleanMappings`** (CSV flow, `data-validation_component.ts`)
The mapping array as it's packaged into a `validationQueue` job — stripped down to just what the validator needs, with reference metadata (`referenceTo`/`relationshipName`/`relationalExtIdField`) re-attached from live field metadata rather than trusted from the in-progress UI state.

**`enhancedMappings`** (both flows)
The mapping array as it's packaged into a `migrationQueue`/`queue` job right before hitting `/ws/migrate` — this is the shape `PayloadBuilderService` and `sort_jobs_by_dependency()` actually consume. If reference metadata didn't survive into `enhancedMappings`, the migration engine effectively can't see it, regardless of what the UI showed.

**Validation queue** vs. **Migration queue**
Two different in-memory lists in two different components. `data-validation_component`'s `validationQueue` holds jobs that have been mapped and validated but not yet migrated. `default_component`'s `migrationQueue` holds jobs that are about to be sent over `/ws/migrate`. `DataTransferService` is the one-shot handoff between them (CSV flow only — the CRM→CRM flow builds `migrationQueue` directly).

**Staging session** / **session ID**
A per-validation-run SQLite file (`SureShift_staging_databases/{crm}/{object}/{session_id}.db`) holding every record from a live-CRM validation pass, split into valid/invalid. Lets the UI re-validate just the rows the user fixed (`/ws/validate-stream` with `isRevalidation: true`) without re-extracting from the source CRM. CSV-uploaded validation (`/api/python/validate`) does **not** create a staging session — it's stateless, single-shot.

**Chunk** / **batch**
A slice of records processed together against a rate-limited or size-limited API. Chunk size is CRM-specific and can be job-configured for Salesforce; Zoho, HubSpot, and Zendesk commonly use batches of up to 100. Not the same as a *validation* chunk (`validation_routes.py` uses 10,000 rows for file uploads; `/ws/validate-stream` uses 1,000 rows).

**`payload`** / **`targetRecord`** / **`originalIndex`**
The output of `PayloadBuilderService.build_payload()`: a list of `{"originalIndex": idx, "targetRecord": {...}}`. `targetRecord` is the fully-shaped, CRM-ready record; `originalIndex` is how a migrator maps a CRM API response back to the original source row for success/error/skip reporting.

**`Target_Id`** / **`Target_Error`** / **`Target_SkipReason`**
Fields every migrator stamps onto the *original* source record (not the payload) before adding it to the success/error/skipped lists — this is what ends up in the audit CSVs. `Target_Id` is the new record's ID in the target CRM; `Target_Error` is the failure reason; `Target_SkipReason` explains why a row was intentionally not written (e.g. update-mode auto-revert, duplicate key within a batch).

**Run checkpoint database**
Per-run SQLite file under `SureShift_staging_databases/runs` by default (or `SURESHIFT_RUNS_DIR`). It stores run/job metadata, frozen source rows, row states, result IDs/errors, edits, raw relationship values, file-transfer checkpoints, and locks. It must remain on persistent storage for restart recovery. Unlike validation staging, the run directory has no default age-based cleanup.

**Segment**
A unit of records submitted through a resumable pass. The runner persists segment outcomes and checks available disk space before sending more work; a process/socket interruption can therefore resume from settled row state.

---

## CRM / auth

**Source** / **target** (as a `role`)
The source is read from and the target is written to. The UI manages one active source slot and one active target slot; connecting a different CRM to a slot replaces that slot's prior CRM connection. A user can connect Salesforce in both slots (e.g. sandbox → production). Backend calls use the role to select the correct credentials.

**Silent token refresh**
The pattern every CRM-calling function follows: try the stored `access_token`, and on a `401`, call `CrmService.refresh_crm_token()` once and retry, all without surfacing anything to the frontend unless the refresh itself also fails.

**SOQL** / **COQL**
Salesforce's and Zoho's respective SQL-like query languages, used for the `extract()` step and for preview/count queries. Zendesk and HubSpot don't have a SQL-like language — Zendesk uses its Search API query syntax, HubSpot uses a `filterGroups` JSON structure.

**Bulk API job** (Salesforce)
Salesforce's async bulk-write mechanism (`/services/async/60.0/job`) — you open a job, submit batches against it, close it, then poll for completion. This is why Salesforce uploads look structurally different from every other migrator (open job → submit → close → poll → fetch per-batch results), instead of a single synchronous bulk-write call.

**`idProperty`** (HubSpot) / **`duplicate_check_fields`** (Zoho) / **`external_id`** (Zendesk)
Each CRM's own name for "the field to match existing records on" during a native upsert call. This is the value of `targetExtIdField`/`dedupeKey`, just passed under a different key per CRM's API contract.

**`show_many` vs. Search API** (Zendesk)
Two different ways to look up an existing Zendesk record by external ID. `show_many.json?external_ids=...` reads the primary table directly (strongly consistent, no lag). `/api/v2/search.json` reads an asynchronous search index that can lag writes by seconds to minutes. Organizations use `show_many`; anything without an equivalent endpoint (tickets, custom objects) falls back to Search and inherits its consistency risk — see `ARCHITECTURE.md` §6.2.

**Manual upsert split** (Zendesk)
What happens when a Zendesk object type has no native bulk-upsert-by-external-id endpoint: the migrator looks up existing records itself, then manually splits the chunk into a `update_many` call and a `create_many` call. This is the one place in the system where existing-record matching is client-resolved instead of delegated to the target CRM's own atomic upsert.

**Org identity**
An identifier (or set of aliases) derived from a CRM connection and saved with a run. Resume/retry/restart is rejected when the currently connected source or target org differs from the original run, preventing a saved target ID from being applied to the wrong CRM tenant.

**Cross-run ID map**
Local per-user SQLite map from source record IDs to target record IDs, scoped by source/target CRM and instance. It allows a later object/run to resolve references to parents already migrated through SureShift; it does not resolve records that were created outside SureShift or removed later.

---

## AI mapping

**AI Auto-Map**
The `/api/metadata/ai-auto-map` pipeline: exact names, business-concept aliases, lexical/type/picklist/role scoring, local Ollama embeddings (`mxbai-embed-large`), and optional LLM reranking. It returns mappings, user-review suggestions, and unmapped required target fields. Ollama is local to the deployment; the service can still make non-semantic matches if it is unavailable.

**Confidence**
A `0–1` composite mapping score. A score at or above the service auto-mapping threshold is returned in `mappings`; lower but plausible scores may appear under `suggestions` for manual review. It is not a calibrated probability that the mapping is correct.

**Business-concept aliases** (`ai_services.py`)
A hand-maintained synonym/concept table (`"fname"` → "first given name", etc.) used to score fields with equivalent meaning even when their literal API names differ. If a new synonym pair is needed for a CRM, this is where it goes.

---

## Filters, picklists, and files

**Migration time filter**
Optional inclusive date range (`field`, `startDate`, `endDate`, `utcOffsetMinutes`) translated to each CRM's query syntax. A start date without an end date means through the caller's current local date; an end date without a start is invalid. The current UI does not support relative-date modes.

**Migrated-parent scope** / **`{{MIGRATED:<Object>}}`**
Query token that expands to IDs of source-side parent records whose target counterparts were previously recorded in the cross-run ID map. Useful for selecting children after a parent migration; requires the same connected CRM org pair.

**Picklist synchronization**
When enabled for a mapping, SureShift adds eligible source/CSV values missing from a supported target picklist before loading records. The CSV analysis endpoint is a dry run. Salesforce additionally checks target values before writes; when sync is off, rows with unknown values are rejected rather than sent.

**Association pseudo-field** / **`__assoc__<object>`**
Synthetic HubSpot mapping field representing a CRM association (for example `__assoc__companies`). HubSpot associations are written/read via the Associations API and are not ordinary properties.

**File migration precheck**
Estimate of source download and target upload API calls against each org's available daily budget. The UI can proceed with the full set or a safe reduced record scope. Only Salesforce → Salesforce supports the Bulk ZIP strategy; other registered CRM pairs use REST.

**Pending report spool**
Local copy of report artifacts queued when Supabase Storage/history is unavailable. Migration History can attempt to upload and finalize these reports later.
