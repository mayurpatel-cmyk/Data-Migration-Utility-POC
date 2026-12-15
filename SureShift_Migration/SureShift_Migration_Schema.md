# SureShift — Database and Storage Schema

The SQL below describes the Supabase tables used by the current application. It is not a complete migration script: create the `migration_reports` Storage bucket and required policies in Supabase, and ensure the `set_validation_history_updated_at()` trigger function exists before creating the validation-history trigger.

The application also keeps operational SQLite databases on the backend host; these are described after the Supabase schema and must not be mistaken for Supabase tables.

```sql
create table public.crm_connections (
  id uuid not null default gen_random_uuid (),
  user_id uuid not null,
  crm_type text not null,
  connection_role text not null,
  access_token text not null,
  refresh_token text null,
  instance_url text null,
  subdomain text null,
  api_domain text null,
  portal_id text null,
  accounts_server text null,
  region text null,
  created_at timestamp with time zone null default now(),
  updated_at timestamp with time zone null default now(),
  environment text null,
  org_id text null,
  constraint crm_connections_pkey primary key (id),
  constraint crm_connections_same_org_allow_key unique (user_id, crm_type, connection_role),
  constraint crm_connections_user_id_fkey foreign KEY (user_id) references auth.users (id) on delete CASCADE
) TABLESPACE pg_default;
```

...........................................................................................

```sql
create table public.migration_history (
  id uuid not null default extensions.uuid_generate_v4 (),
  user_id uuid null,
  session_id text null,
  source_crm text null,
  target_crm text null,
  target_object text null,
  total_records integer null,
  success_count integer null,
  error_count integer null,
  pdf_url text null,
  created_at timestamp with time zone null default now(),
  success_csv_url text null,
  error_csv_url text null,
  started_at timestamp with time zone null,
  duration_seconds integer null,
  skipped_count integer null default 0,
  operation_mode text null,
  skipped_csv_url text null,
  error_summary jsonb null,
  query_used text null,
  time_filter_used jsonb null,
  migration_mode text null,
  source_mode text null,
  run_type text null,
  retry_round integer null,
  run_id text null,
  parent_run_id text null,
  constraint migration_history_pkey primary key (id),
  constraint migration_history_user_id_fkey foreign KEY (user_id) references auth.users (id) on delete CASCADE
) TABLESPACE pg_default;

create index IF not exists idx_migration_history_user_created on public.migration_history using btree (user_id, created_at desc) TABLESPACE pg_default;
```


...........................................................................................
```sql
create table public.users (
  id uuid not null,
  email text null,
  full_name text null,
  constraint users_pkey primary key (id),
  constraint users_id_fkey foreign KEY (id) references auth.users (id)
) TABLESPACE pg_default;
```


........................................................................................

```sql
create table public.validation_history (
  id uuid not null default gen_random_uuid (),
  user_id uuid not null,
  session_id text not null,
  source_crm text not null,
  target_crm text null,
  target_object text not null,
  total_records integer not null default 0,
  valid_count integer not null default 0,
  invalid_count integer not null default 0,
  duplicate_count integer not null default 0,
  invalid_csv_url text null,
  error_summary jsonb null,
  created_at timestamp with time zone not null default now(),
  updated_at timestamp with time zone not null default now(),
  query_used text null,
  time_filter_used jsonb null,
  valid_csv_url text null,
  pdf_url text null,
  constraint validation_history_pkey primary key (id),
  constraint validation_history_user_id_fkey foreign KEY (user_id) references auth.users (id) on delete CASCADE
) TABLESPACE pg_default;

create unique INDEX IF not exists validation_history_session_id_key on public.validation_history using btree (session_id) TABLESPACE pg_default;

create index IF not exists validation_history_user_id_idx on public.validation_history using btree (user_id) TABLESPACE pg_default;

create index IF not exists validation_history_created_at_idx on public.validation_history using btree (created_at desc) TABLESPACE pg_default;

create trigger trg_validation_history_updated_at BEFORE
update on validation_history for EACH row
execute FUNCTION set_validation_history_updated_at ();
```

## Connection and history notes

- `crm_connections.portal_id` is optional and used to identify HubSpot portals when available. It is not included in older deployments; HubSpot OAuth code falls back to inserting the connection without it when the column is absent. Adding it is recommended for stable HubSpot organization identity.
- The table constraint shown above permits one row per user/CRM/role, but the current OAuth callback replaces any prior connection in the same source/target role. The UI therefore treats source and target as two active slots, not four simultaneously connected CRM types.
- `migration_history` includes run lineage and summary columns (`run_id`, `parent_run_id`, `run_type`, `retry_round`), query/time-filter details, operation/source modes, and report URLs. Keep the report bucket private and use authenticated/signed URLs according to deployment policy.
- `validation_history.session_id` must be unique for report upserts. The SQL defines a unique index on it. `user_id` is used to scope history and analytics API queries.
- The `users` table is shown for optional profile metadata; authentication itself is Supabase Auth (`auth.users`).

## Backend-local SQLite state

These databases are created and migrated by the backend at runtime. They are not Supabase schema objects:

| State | Default location | Purpose / retention |
|---|---|---|
| Validation staging | `SureShift_staging_databases/{crm}/{object}/{session_id}.db` | `records` table stores valid/invalid JSON rows and validation errors; `session_meta` stores items such as the query used. An hourly cleanup task removes files older than seven days by default. |
| Migration runs | `SureShift_staging_databases/runs/{user_id}/{run_id}.db` (override with `SURESHIFT_RUNS_DIR`) | `run`, `job`, `extracted`, `row_state`, `kv`, `pending_revert`, `ref_raw`, `row_prior`, and `row_edit` tables store frozen inputs, progress/results, retry state, corrections, locks, and file checkpoints. No default age-based cleanup is configured. |
| Cross-run ID maps | `SureShift_id_maps/{user_id}.db` | `id_mappings` stores source→target IDs scoped by CRM pair, org/instance, object, and source ID. This enables relationship resolution across separate runs. |
| Pending report spool | `pending_reports/` (override with `REPORT_SPOOL_DIR`) | Local report artifacts and metadata waiting for Supabase upload/history persistence. Migration History can retry synchronization. |

Use persistent, access-controlled storage for these paths. Do not mount them as ephemeral container filesystems when run resume, cross-run relationships, or pending reports must survive restarts. Apply an explicit retention/backup policy for run databases and ID maps; avoid deleting them while recovery or future relationship resolution is required.