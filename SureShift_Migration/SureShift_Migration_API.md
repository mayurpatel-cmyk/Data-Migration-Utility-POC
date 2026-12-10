# SureShift — API Reference

REST + WebSocket endpoints, grouped by route file. Protected REST routes use `current_user = Depends(get_current_user)`; `/ws/migrate` and `/ws/validate-stream` validate an `authToken` in their first JSON message. Login, signup, refresh, and password-reset endpoints are public; MFA login verification requires a short-lived pending session, and MFA factor management is authenticated. `POST /api/python/extract-headers` is public. Use HTTPS/WSS outside local development.

For domain terms used below (dedupe key, self/cross-reference, staging session, etc.), see `GLOSSARY.md`. For the system this API sits in front of, see `ARCHITECTURE.md`.

---

## auth_routes.py

These routes are mounted under `/api/auth`.

| Method and path | Request | Notes |
|---|---|---|
| `POST /api/auth/signup` | `{"email","password","full_name"}` | Creates a Supabase Auth user |
| `POST /api/auth/login` | `{"email","password"}` | Sets HttpOnly session cookies; when the account has a verified TOTP factor, returns `mfa_required` and does not issue the normal session yet |
| `POST /api/auth/mfa/verify` | `{"factor_id","code"}` | Verifies login TOTP and then issues the normal HttpOnly session cookies |
| `GET /api/auth/mfa/factors` | None | Authenticated; lists the user's MFA factors |
| `POST /api/auth/mfa/enroll` | No body | Authenticated; returns TOTP QR code and setup secret |
| `POST /api/auth/mfa/enroll/verify` | `{"factor_id","code"}` | Verifies initial TOTP enrollment |
| `DELETE /api/auth/mfa/factors/{factor_id}` | None | Authenticated with AAL2 when a verified factor is enrolled |
| `POST /api/auth/refresh` | Refresh cookie | Exchanges the HttpOnly refresh cookie for a new session |
| `POST /api/auth/logout` | No body | Signs out the current Supabase client |
| `POST /api/auth/forgot-password` | `{"email"}` | Sends password-reset email when applicable |
| `PUT /api/auth/update-email` | `{"new_email"}` | Authenticated; sends email confirmation |

## crm_routes.py

These routes are mounted under `/api/crm`. Login URL endpoints require an authenticated SureShift user and return an external provider URL; provider callbacks store the CRM connection and redirect to the frontend.

| Method and path | Parameters | Purpose |
|---|---|---|
| `GET /api/crm/auth/salesforce/login` | `side=source|target`, optional `environment=production|sandbox` | Start Salesforce PKCE OAuth |
| `GET /api/crm/auth/salesforce/callback` | OAuth `code`, `state` | Salesforce callback |
| `GET /api/crm/auth/zoho/login` | `side`, optional `region` (defaults to `IN`) | Start Zoho OAuth |
| `GET /api/crm/auth/zoho/callback` | OAuth `code`, `state` | Zoho callback |
| `GET /api/crm/auth/zendesk/login` | `side`, `subdomain` | Start Zendesk OAuth |
| `GET /api/crm/auth/zendesk/callback` | OAuth `code`, `state` | Zendesk callback |
| `GET /api/crm/auth/hubspot/login` | `side` | Start HubSpot OAuth |
| `GET /api/crm/auth/hubspot/callback` | OAuth `code`, `state` | HubSpot callback |
| `GET /api/crm/connections` | None | List connection status |
| `DELETE /api/crm/connections/{side}` | `side=source|target` | Disconnect the selected slot |

The `side` value selects the source or target slot. Connecting a new CRM replaces the current connection in that slot.

---

## metadata_routes.py

### `GET /api/metadata/{crm_id}/objects`

List the available objects for a connected CRM.

| Param | In | Notes |
|---|---|---|
| `crm_id` | path | `salesforce` \| `zoho` \| `zendesk` \| `hubspot` |
| `role` | query, default `source` | `source` or `target` — which connection slot to use |

Silently refreshes the CRM token and retries once on a `401` from the CRM. Returns `400` for an unsupported `crm_id`.

**Response:** shape is whatever `CrmMetadataService.fetch_<crm>_objects` returns — treat as CRM-specific; the frontend normalizes it.

---

### `GET /api/metadata/{crm_id}/fields/{object_name}`

List fields (with type/picklist/required/reference metadata) for one object.

| Param | In | Notes |
|---|---|---|
| `crm_id` | path | Same as above |
| `object_name` | path | CRM object API name |
| `role` | query, default `source` | |

Same silent-refresh behavior as the objects endpoint. This is the source of the `type`, `referenceTo`, `isRequired`, `picklistValues`, `length` etc. that the frontend attaches to each mapping row and that the validators read via `target_rules[field]`.

---

### `POST /api/metadata/preview-filter`

Run a scoped preview query against a CRM object before committing to a full extraction.

**Body** (`PreviewFilterPayload`):
```json
{
  "crmId": "salesforce",
  "objectName": "Account",
  "query": "",
  "headers": ["Name", "Industry"],
  "limit": 5,
  "role": "source"
}
```
`query` is CRM-native: SOQL fragment for Salesforce, COQL for Zoho, Zendesk search syntax, HubSpot filter JSON. `400` if `objectName` is missing.

**Response:** preview rows from `CrmQueryService.execute_<crm>_query`.

---

### `POST /api/metadata/ai-auto-map`

Hybrid field-mapping pipeline: exact-name and business-concept matches, lexical/type/picklist/role scoring, local Ollama semantic embeddings, and optional LLM reranking. Ollama is local; if it is unavailable the service can still produce non-semantic matches.

**Body** (`AiAutoMapPayload`):
```json
{
  "sourceFields": [{"name": "Company", "type": "string"}],
  "targetFields": [{"name": "Name", "type": "string"}]
}
```

**Response:**
```json
{
  "mappings": [
    {"sourceField": "Company", "targetField": "Name", "confidence": 0.94, "matchType": "concept", "reason": "Same business meaning"}
  ],
  "suggestions": [],
  "unmappedRequired": []
}
```
`400` if either field array is empty. Restricted system fields and reference/ID fields are excluded from mapping candidates. Confidence is a composite score; review suggestions and lower-confidence mappings before running.

### `GET /api/metadata/migrated-parents`

Returns counts of parent objects that already have source-to-target ID mappings for the supplied CRM pair.

Query parameters: `sourceCrm`, `targetCrm`.

**Response:** `{"parents":{"Account":5}}`

These mappings are local to the backend host and scoped by user, CRM pair, and CRM instance/org.

### `POST /api/metadata/picklist-analyze`

Dry-run preview of CSV values not present in the selected target object's picklists. This endpoint does not modify the target.

```json
{
  "targetCrmId": "salesforce",
  "targetObject": "Account",
  "fields": [{"csvField": "Industry", "targetField": "Industry", "values": ["Retail", "New Value"]}]
}
```

Returns `{"success":true,"fields":[...],"skipped":[...],"failed":[...]}`. `fields` is capped at 100 and each value list at 50,000; supported CRMs are controlled by `MultiCrmPicklistSyncService`.

---

## validation_routes.py

### `POST /api/python/extract-headers`

`multipart/form-data`, field `file` — a `.csv`/`.xlsx`/`.xls` upload. No auth dependency on this one (unlike the others in this file).

**Response:**
```json
{
  "sheets": ["Sheet1"],
  "headersMap": { "Sheet1": ["Name", "Email", "Amount"] }
}
```
For Excel, every sheet's header row is returned so the UI can prompt for a sheet choice when there's more than one.

---

### `POST /api/python/validate`

`multipart/form-data`: `file` (upload) + `config` (JSON string, form field).

**`config` shape:**
```json
{
  "mappings": [{"csvField": "Email", "sfField": "Email", "type": "email"}],
  "dedupeKey": "External_Id__c",
  "sheetName": "Sheet1",
  "sfRules": { "Email": {"required": true, "type": "email"} },
  "dateFormat": "",
  "targetCrmId": "salesforce"
}
```
Stages the upload in bounded 1 MiB reads, then validates `.csv` and `.xlsx` rows in 2,000-record chunks. Results are stored in an owner-scoped SQLite database; the response contains counts and only the first 50 valid and invalid rows. The upload limit defaults to 2 GiB and can be changed with `SURESHIFT_MAX_MIGRATION_UPLOAD_BYTES`. Legacy `.xls` and arbitrary binary formats are not supported.

**Response:**
```json
{
  "validationId": "32-character-id",
  "cleanFileId": "32-character-id",
  "stats": {"total": 500, "valid": 480, "invalid": 20, "duplicates": 3},
  "invalidRecords": [{"rowNumber": 7, "originalRow": {...}, "errors": "[Email: Invalid Email format.] "}],
  "validRecords": [{...}],
  "invalidRecordsPageSize": 50
}
```

---

### `POST /api/python/validate-staged`

JSON body: `{"fileId": "<id from /api/migration/upload>", "config": <same config object shown above>}`. Uses the already-staged, owner-scoped upload, so the file is transferred only once. Validation scans all records but bounds memory by chunk size; full records and errors remain on disk.

### `GET /api/python/validation/{validation_id}/invalid-records?offset=0&limit=50`

Returns an owner-checked page of invalid rows and the total invalid count (`limit` is capped at 200).

### `POST /api/python/validation/{validation_id}/revalidate`

JSON body: `{"records": [...]}` containing at most 200 edited rows, each retaining its `_originalRowNumber`. Updates persisted results and regenerates the cleaned staged CSV.

### `GET /api/python/validation/{validation_id}/export/{valid|invalid|duplicates}`

Streams a CSV export from the persisted result database without materializing the full result in the browser.

Validation result databases and staged upload files are removed by the hourly cleanup sweep after seven days by default.

---

### `POST /api/python/revalidate`

JSON body, no file — re-runs validation over records already in memory client-side.

```json
{
  "records": [{...}],
  "mappings": [...],
  "dedupeKey": "",
  "sfRules": {...},
  "dateFormat": "",
  "targetCrmId": "salesforce"
}
```

**Response:** same shape as `/api/python/validate`'s response (single-chunk `process_validation_batch` result, not aggregated).

---

### `GET /api/validation/sessions`

Lists up to 10 recent validation staging sessions (SQLite files under `SureShift_staging_databases/{crm}/{object}/{session_id}.db`), most recent first. The backend runs an hourly cleanup sweep and deletes staging files older than seven days by default.
File-validation results created by `/api/python/validate` or `/api/python/validate-staged` use the separate owner-scoped result APIs above and are not listed here.

**Response:**
```json
{
  "sessions": [
    {"sessionId": "salesforce_account_20260810_143000_a1b2c3d4", "crm": "Salesforce", "object": "Account", "date": "2026-08-10 14:30", "sizeMb": 2.1, "timestamp": 1754837400.0}
  ]
}
```
⚠️ **Ownership limitation:** this endpoint only requires a valid login; it cannot prove that a staging session belongs to the caller because the staging path/database has no session owner. The audit-download route has the same limitation. Do not expose these endpoints to untrusted users in a shared deployment without adding ownership checks.

---

## migration_routes.py

### `POST /api/migration/upload`

Authenticated multipart upload for the file-based migration screen. Accepts UTF-8 `.csv` and `.xlsx` files, stages the file under an owner-scoped server directory, and returns a random `fileId`, sheet names, headers, and a five-row preview. The browser sends that `fileId` with each queued job instead of serializing every source row into the migration WebSocket message. Staged uploads are removed by the hourly cleanup sweep after seven days by default; a migration attempt refreshes the upload's expiry. The configured upload limit defaults to 2 GiB (`SURESHIFT_MAX_MIGRATION_UPLOAD_BYTES`); Nginx allows up to 2 GiB on this route. Legacy `.xls` files are not supported. The current migration engine still materializes the staged rows and payload in backend memory, so the file-reference transport avoids browser freezes but does not yet guarantee bounded-memory processing for million-row files.

### `WS /ws/migrate`

The core migration driver. First message from the client is the full job payload:

```json
{
  "authToken": "...",
  "queue": [
    {
      "sourceCrmId": "salesforce",
      "targetCrmId": "zoho",
      "targetObject": "Contacts",
      "sourceObject": "Contact",
      "extractionQuery": "",
      "mappings": [
        {
          "sourceField": "Email", "targetField": "Email", "type": "string",
          "referenceTo": null, "relationshipName": null, "relationalExtIdField": null
        }
      ],
      "operationMode": "upsert",
      "batchSize": 5000,
      "externalIdField": "External_Id__c",
      "migrateAttachments": false,
      "migrateFiles": false
    }
  ]
}
```

For a CSV-sourced job, set `sourceCrmId: "csv"` and include `sourceRecords: [...]` directly on the job instead of `sourceObject`/`extractionQuery` — `extract()` is skipped entirely for those.

`migrationTimeFilter` on a job is an optional date-range object, typically `{"field":"LastModifiedDate","startDate":"2026-01-01","endDate":"2026-01-31","utcOffsetMinutes":330}`. It is translated to CRM-specific clauses and also applies to previews/prechecks where supported.

Jobs are topologically sorted by reference dependency (`sort_jobs_by_dependency`, see `ARCHITECTURE.md` §4) before execution, which can inject synthetic `isPass3Patch` jobs for circular references. A file-based CSV/XLSX job may include `sourceFileId` and `sheetName`; the server reads that staged file, while CRM-to-CRM jobs retain their existing source extraction flow. The server streams progress messages for the duration of the connection and closes it when the queue completes:

```json
{"log": "[Contacts] Standard Sync: Injecting data stream into Zoho CRM...", "status": "Running"}
```

For `mode:"start"`, the server returns a message containing `runId` before doing the work; persist it for recovery. Other modes require a `runId`:

```json
{"authToken":"...","mode":"resume","runId":"run_..."}
{"authToken":"...","mode":"retry_failed","runId":"run_...","onlyQueued":true}
{"authToken":"...","mode":"restart","runId":"run_...","acknowledgeDuplicates":true}
```

`resume` continues unsettled work; `retry_failed` forks a child run from a completed run; `restart` replays the saved configuration and may create duplicates. `includeFailed:true` on resume requeues failures. The websocket streams status/log messages and ends after the queue is complete or interrupted; persist the returned `runId` and use the run API below to inspect/recover work. File migration requested in a job uses the matching CRM adapters and checkpoints completed file IDs.

---

### `WS /ws/validate-stream`

Two message shapes over the same endpoint, distinguished by `isRevalidation`:

**Initial validation** (`isRevalidation` absent/false) — extracts live from a source CRM and stages results to a new SQLite session:
```json
{
  "authToken": "...",
  "crmId": "salesforce",
  "targetCrmId": "zoho",
  "objectName": "Contact",
  "query": "",
  "mappings": [...],
  "dedupeKey": "",
  "sfRules": {...}
}
```
Streams progress every 1,000-row chunk (`"Validated N records so far..."`) and a final message with `sessionId` for use in re-validation or the audit download endpoint.

**Re-validation** (`isRevalidation: true`) — re-checks specific records the person fixed in the UI, against an existing staging session:
```json
{
  "authToken": "...",
  "isRevalidation": true,
  "sessionId": "salesforce_contact_20260810_143000_a1b2c3d4",
  "fixedRecords": [{"_db_id": 42, "Email": "corrected@example.com"}],
  "mappings": [...],
  "dedupeKey": "",
  "sfRules": {...},
  "targetCrmId": "salesforce"
}
```
`_db_id` on each fixed record identifies the staging row to replace; rows without it are treated as new inserts into the staging DB. Returns `"Error: Staging session expired."` and closes if `sessionId` no longer has a staging file on disk.

**Final response (both modes):**
```json
{
  "log": "Stream Validation Complete: 500 total records.",
  "status": "Validation Passed",
  "stats": {"total": 500, "valid": 480, "invalid": 20, "duplicates": 3},
  "invalidRecords": [{"originalRow": {..., "_db_id": 7}, "errors": "..."}],
  "sessionId": "..."
}
```
`invalidRecords` is capped at 500 rows per response even if more failed — the staging DB holds the full set.

---

### `GET /api/audit/download/{session_id}`

Downloads records from a staging session as CSV.

| Param | In | Notes |
|---|---|---|
| `session_id` | path | From a validate-stream response |
| `type` | query, default `valid` | `valid` or (presumably) `invalid` — check `download_validation_audit` for the exact set of accepted values before relying on this |

`type` accepts `valid` or `invalid`; invalid exports include a `Validation_Errors` column. Rejects malformed session IDs. See the staging-session ownership caveat above.

---

### `GET /api/metadata/{crm_id}/count/{object_name}`

Cheap record-count check (e.g. to warn "you're about to migrate 40,000 records" before a full extraction).

| Param | In | Notes |
|---|---|---|
| `crm_id` | path | |
| `object_name` | path | |
| `role` | query, default `source` | |
| `query` | query, default `""` | Same CRM-native filter syntax as `preview-filter` |

Silent token refresh on `401`, same pattern as every other metadata route.

**Response:** `{"count": 1234, "approximate": false}` (`approximate` can be true for scoped queries whose CRM query semantics may overcount).

---

## migration_history.py

### `GET /api/migration-history`

Lists the calling user's past migration sessions, most recent first. Supports optional filters: `source_crm`, `target_crm`, `target_object`, `start_date`, and `end_date` (inclusive `YYYY-MM-DD`). Results are paged internally to avoid PostgREST's default row cap.

**Response:**
```json
{
  "success": true,
  "history": [
    {
      "id": "...", "user_id": "...", "session_id": "...",
      "source_crm": "salesforce", "target_crm": "zoho", "target_object": "Contact",
      "total_records": 500, "success_count": 480, "error_count": 20,
      "pdf_url": "https://.../reports.pdf",
      "success_csv_url": "https://.../success.csv",
      "error_csv_url": "https://.../error.csv"
    }
  ]
}
```

---

### `GET /api/validation-history`

Lists validation runs with the same optional filters as migration history. Returns `{"success":true,"history":[...]}` including validation counts and report URLs.

### `GET /api/analytics/summary`

Returns dashboard aggregates across migration and validation history, with the same filters. Response fields include `overview`, `byObject`, `byPathway`, `trend`, `topErrors`, and `validationByObject`.

### `POST /api/migration-history/sync-pending`

Attempts to upload locally spooled reports and complete pending history rows for the authenticated user. Requires the `Authorization: Bearer <Supabase access token>` header.

---

## run_routes.py

All routes below require authentication. Runs are stored in local SQLite; access to a colleague's run is allowed only when the caller is connected to the same CRM org pair.

| Method and path | Purpose |
|---|---|
| `GET /api/runs` | List the caller's runs |
| `GET /api/runs/recoverable` | List unfinished/failed runs for the currently connected org pair, including eligible colleague runs |
| `GET /api/runs/{run_id}` | Get summary, per-job progress, and job columns |
| `GET /api/runs/{run_id}/export/{success|error}` | Stream a completed run's success or error CSV without loading it into the browser |
| `GET /api/runs/{run_id}/failures` | Page through error/blocked records, optionally filtering by job, search, or error group |
| `GET /api/runs/{run_id}/queued` | View rows queued for retry, including corrected-value diffs |
| `PATCH /api/runs/{run_id}/records` | Edit up to 500 records and queue the edited rows for a subsequent retry/resume |
| `POST /api/runs/{run_id}/records/requeue` | Requeue selected rows or all rows matching the supplied filter |
| `POST /api/runs/{run_id}/records/discard` | Remove selected queued rows from retry |
| `POST /api/runs/{run_id}/records/mass-update` | Set a field value across failed rows matching an error filter/group |
| `POST /api/runs/{run_id}/cancel` | Request stop at the next migration segment boundary |

`failures` accepts `state=error|blocked`, `jobIdx`, `search`, `errorKey`, `offset`, and `limit` (maximum 200). Requeue/discard request bodies support selected row references or `allMatching:true`; consult `run_routes.py` models for the full field constraints.

## file_migration_routes.py

These authenticated REST endpoints use registered file adapters for Salesforce, Zoho, Zendesk, and HubSpot.

### `POST /api/migration/files/estimate`

Estimate file migration API usage for supplied `parentIds`. Optional inputs include `sourceCrm`, `targetCrm`, `sourceObject`, file toggles, `safetyThreshold`, reserved call counts, and `strategy` (`rest` or `bulk_zip`). Response includes source/target budgets, estimated calls/file counts, safe scope, and whether acknowledgment is required.

### `POST /api/migration/files/precheck`

Estimate linked-file migration for a source object plus CRM-native query and optional `migrationTimeFilter`. Same budget response, scoped to records selected by that query.

### `POST /api/migration/files/run`

Runs file migration for an `idMap` (`source record ID` → `target record ID`). Requires `scope:"full"|"limited"|"cancel"`; limited scope also needs `safeRecordCount`. Supply `sourceCrm`/`targetCrm` and source/target object names where required by Zoho/HubSpot/Zendesk adapters. Pass previously migrated attachment/content-version IDs to resume an interrupted standalone file call. In an integrated `/ws/migrate` job, run checkpoints manage this state.

## Staging maintenance

### `POST /api/admin/staging/cleanup`

Manually removes validation staging DB files older than `max_age_hours` (default seven days). Requires authentication; `max_age_hours` must be positive.

### `GET /health`

Unauthenticated process health check; returns `{"status":"ok"}`.

## Conventions across every endpoint

- **Silent token refresh**: every route that calls out to a connected CRM tries the stored `access_token` first, and on a `401` calls `CrmService.refresh_crm_token(user_id, crm_type, role)` once before retrying. This is invisible to the frontend — it never sees a `401` from a CRM call unless the refresh token itself is also expired (in which case you get a `401` asking the user to reconnect).
- **`role` is always `source` or `target`**, never inferred — the user has active source and target connection slots, so every metadata/extraction call needs to say which slot it means.
- **Two mapping key conventions** appear in request bodies throughout: `csvField`/`sfField` (CSV-sourced flow) and `sourceField`/`targetField` (CRM→CRM flow). Every backend consumer reads both; when building a new request body, prefer `sourceField`/`targetField` unless you're specifically feeding the CSV validation endpoints, which use `csvField`/`sfField` by convention.
