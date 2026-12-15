# SureShift

CRM-to-CRM (and CSV-to-CRM) data migration platform. Angular frontend, FastAPI backend, Supabase for auth/storage, and a local Ollama model for AI field-mapping suggestions. The record migration engine has adapters for Salesforce, Zoho CRM, Zendesk, and HubSpot. File/attachment migration has adapters for all four; file support still depends on the selected CRM objects and file types.

The current implementation also includes resumable migration checkpoints, failed-record correction/retry, cross-run ID mapping for relationships, CRM-specific picklist synchronization, parent-scoped and date-filtered extraction, cross-CRM file migration with API-budget prechecks, HubSpot associations, validation/migration history, and a migration analytics dashboard. See `SureShift_Migration_Documentation.md` for feature behavior and `SureShift_Migration_API.md` for endpoint contracts.

New here? Read in this order:
1. **This file** — get it running locally.
2. `SureShift_Migration_GLOSSARY.md` — decode the domain jargon (external ID, resumable runs, self-reference, and more).
3. `SureShift_Migration_Architecture.md` — system layers, persistent state, and execution flow.
4. `SureShift_Migration_API.md` — REST/WebSocket endpoint reference.
5. `SureShift_Migration_Documentation.md` — the feature inventory, CRM limitations, and end-user migration manual.

---

## Prerequisites

- **Python 3.11** (the backend Dockerfile uses `python:3.11-slim`)
- **Node.js 20 + npm** (the frontend Dockerfile uses Node 20; Angular dependencies are version 21)
- **Ollama**, running with the `mxbai-embed-large` embedding model pulled — used for semantic AI Auto-Map. The AI mapping service degrades to its local exact/concept/lexical/type matching when Ollama is unavailable. Optional LLM reranking requires a separately pulled model configured by `OLLAMA_RERANK_MODEL`.
- **A Supabase project** — used for auth (`supabase.auth`), storing CRM OAuth connections (`crm_connections` table), migration history (`migration_history` table), and audit report storage (a `migration_reports` storage bucket).
- **OAuth apps registered with each CRM you intend to connect** (Salesforce, Zoho, Zendesk, HubSpot) — set the callback URLs to this backend's `/api/crm/auth/{crm}/callback` endpoints. HubSpot file migration additionally needs file read/write scopes.

> This document covers configuration and environment, not exact package versions — check the repo's own `requirements.txt` (backend) and `package.json` (frontend) for pinned versions before assuming anything here is exhaustive.

---

## Environment variables

Set these for the **backend** process:

| Variable | Used by | Notes |
|---|---|---|
| `SF_CLIENT_ID` / `SF_CLIENT_SECRET` | `crm_service.py` | Salesforce connected app. Token refresh also branches on `environment == "sandbox"` per-connection (stored, not an env var) to pick `test.salesforce.com` vs. `login.salesforce.com`. |
| `ZOHO_CLIENT_ID` / `ZOHO_CLIENT_SECRET` | `crm_service.py` | Zoho OAuth client. Per-connection `accounts_server` (stored) defaults to `https://accounts.zoho.com` — override per data-center region if needed. |
| `ZD_CLIENT_ID` / `ZD_CLIENT_SECRET` | `crm_service.py` | Zendesk OAuth client. |
| `HS_CLIENT_ID` / `HS_CLIENT_SECRET` | `crm_service.py` | HubSpot OAuth client. |
| `FASTAPI_BACKEND_URL` | `crm_routes.py` | Public backend origin used to construct OAuth redirect URIs. Defaults to `http://localhost:8000`. |
| `ANGULAR_FRONTEND_URL` | `crm_routes.py`, `auth_service.py` | Frontend origin for OAuth and password-reset redirects. Defaults to `http://localhost:4200`. |
| `ALLOWED_ORIGINS` | `main.py` | Comma-separated CORS allowlist; defaults to `http://localhost:4200`. |
| `SUPABASE_URL` / `SUPABASE_KEY` | `utils/config.py` | Required for auth, connection storage, history, reports, and the `migration_reports` bucket. |
| `SUPABASE_SSL_VERIFY` | `utils/config.py` | Defaults to `true`. Setting it false is refused outside local/development environments. |
| `SUPABASE_DB_TIMEOUT`, `SUPABASE_STORAGE_TIMEOUT` | `utils/config.py` | Supabase request timeouts; defaults are 30s and 180s. |
| `SUPABASE_FORCE_HTTP1` | `utils/config.py` | Optional HTTP/1.1 mode for environments where Supabase HTTP/2 is unreliable. |
| `OLLAMA_BASE_URL` | `ai_services.py` | Defaults to `http://127.0.0.1:11434/api`; in container deployments it must resolve to the Ollama service. |
| `OLLAMA_EMBED_MODEL` | `ai_services.py` | Defaults to `mxbai-embed-large`. |
| `OLLAMA_RERANK_MODEL` | `ai_services.py` | Optional; empty disables LLM reranking. |
| `SURESHIFT_RUNS_DIR` | `store.py` | Optional persistent directory for resumable migration-run SQLite databases. Defaults under `SureShift_staging_databases/runs`. |
| `SURESHIFT_MIN_FREE_MB` | `resumable_runner.py` | Minimum free space on the run volume before sending another segment; defaults to 200 MB. |
| `REPORT_SPOOL_DIR` | `audit_service.py` | Optional location for reports queued locally when Supabase is unavailable; defaults to `pending_reports`. |
| `NETWORK_PROBE_ENABLED`, `NETWORK_PROBE_TIME`, `NETWORK_PROBE_TZ`, `PROBE_BUCKET` | `network_probe_service.py` | Optional daily Supabase network probe. Defaults enabled at 11:00 server-local time, using `migration_reports`. |
| `DISABLE_SSL_VERIFY` | `main.py` | Development-only opt-out for outbound TLS verification. The backend refuses this outside local/development. Keep enabled in production. |

CRM OAuth app variables:

| Variable | CRM |
|---|---|
| `SF_CLIENT_ID`, `SF_CLIENT_SECRET` | Salesforce |
| `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET` | Zoho |
| `ZD_CLIENT_ID`, `ZD_CLIENT_SECRET` | Zendesk |
| `ZD_ACCESS_TOKEN_TTL`, `ZD_REFRESH_TOKEN_TTL` | Zendesk OAuth token lifetimes (defaults: 7200s and 2592000s) |
| `HS_CLIENT_ID`, `HS_CLIENT_SECRET`, optional `HS_REDIRECT_URI`, `HS_OPTIONAL_SCOPES` | HubSpot |

The frontend backend origins are configured in `Frontend/src/environments/environment.ts` and `environment.prod.ts` (`apiUrl` and `wsUrl`).

---

## Backend setup

```bash
# from Python-Service
python -m venv venv
venv\Scripts\Activate.ps1       # Windows PowerShell
pip install -r requirements.txt

# set the env vars from the table above, e.g. via a .env file + python-dotenv,
# or export them directly in your shell / deployment config

python -m uvicorn app.main:app --reload --port 8000
```

Known Python dependencies from `Python-Service/requirements.txt`: FastAPI, Uvicorn/Gunicorn, pandas, NumPy, OpenPyXL, HTTPX, Supabase, `fpdf2`, PyCountry, and supporting packages.

## Frontend setup

```bash
# from Frontend
npm ci
npm start
```

Known frontend dependencies from `Frontend/package.json`: Angular 21, RxJS, SheetJS (`xlsx`), `ngx-toastr`, `sweetalert2`, Chart.js/ApexCharts, and the Angular CDK.

---

## Running it end-to-end locally

1. Start Ollama (`ollama serve`, with `mxbai-embed-large` pulled) if you want AI Auto-Map to work.
2. Start the FastAPI backend.
3. Start the Angular frontend at `http://localhost:4200`.
4. Sign up / log in (Supabase auth — `auth_service.py`).
5. Under Connections, OAuth-connect a `source` and a `target` CRM (or skip straight to the CSV flow, which only needs a `target` connection).
6. Either:
   - **CRM → CRM**: choose source/target CRMs, query and map objects, validate, and run. The run is checkpointed and can be resumed after an interruption.
   - **CSV → CRM**: upload CSV/XLSX, map and validate, then route the validated queue into the migration UI.
7. For file migration, enable attachments/files on the job and review the API-budget precheck. Non-Salesforce-to-Salesforce pairs use the REST strategy; Salesforce-to-Salesforce can use REST or Bulk ZIP.

## Smoke-testing your setup

- `GET /api/metadata/{crm_id}/objects?role=target` for a connected CRM should return a real object list — confirms OAuth + token storage + metadata fetching all work.
- `POST /api/python/extract-headers` with a small CSV should return its headers instantly — confirms the file-upload path works independent of any CRM connection.
- `POST /api/metadata/ai-auto-map` with matching source/target fields should return mappings and/or suggestions. Matching may still work when Ollama is down, but semantic scores/reranking require the configured local model.
- `GET /health` should return `{"status":"ok"}`.

## Local state and retention

- Validation staging databases are stored beneath `SureShift_staging_databases` and swept hourly after seven days by the backend lifespan task.
- Migration run checkpoints are SQLite databases beneath `SureShift_staging_databases/runs` by default (or `SURESHIFT_RUNS_DIR`). Keep this directory on persistent storage; it has no configured age-based cleanup.
- Cross-run source-to-target ID mappings live in `SureShift_id_maps`.
- Pending audit report uploads are spooled beneath `pending_reports` by default and can be synced from Migration History when Supabase connectivity returns.

Back up these local state directories as required for your operational recovery policy. Do not mount them as ephemeral container storage if runs need to survive restarts.

## Where things live (quick map)

```
Backend routes:     metadata_routes.py, validation_routes.py, migration_routes.py, run_routes.py,
                      file_migration_routes.py, migration_history.py
Backend services:   crm_service.py, crm_metadata_service.py, crm_query_service.py,
                      payload_builder.py, validator_service.py, ai_services.py,
                      parent_scope_service.py, id_mapping_service.py, resumable_runner.py, store.py
Per-CRM migrators:  salesforce_migrator.py, zoho_migrator.py, zendesk_migrator.py,
                      hubspot_migrator.py, cross_crm_file_migrator.py
Per-CRM validators: salesforce_validator.py, zoho_validator.py, zendesk_validator.py,
                     hubspot_validator.py, base_validator.py (fallback), validator_factory.py
Frontend:           API-mapping_component (CRM mapping, query, run recovery and file precheck),
                     data-validation_component (CSV upload/validate), default_component (CSV migration),
                     Migration-dashboard and Migration-history
```

See `ARCHITECTURE.md` for how these actually connect.

> **Container note:** the checked-in `docker-compose.yml` currently refers to `./frontend` and `./backend-python`, while the repository directories are `Frontend` and `Python-Service`; it also does not configure the required Supabase and CRM OAuth secrets. Do not treat that compose file as a verified deployment recipe without correcting and supplying those settings.
