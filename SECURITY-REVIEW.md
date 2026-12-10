# Security Review

**Assessment date:** 2026-12-09  
**Review type:** Read-only static review of first-party application code and configuration

## Executive summary

This review found four security issues: one Critical, two High, and one Medium. The repository alone does not establish that the application is secure or that an organization is ISO 27001 or otherwise certified. These findings are based on code inspection; no live systems, external services, infrastructure, or tenant configuration were tested.

## Findings

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🔴 CRITICAL | `Python-Service/app/api/crm_routes.py` | 153-168 | Zoho OAuth callback accepts a caller-controlled `accounts-server` URL for the token exchange, which includes OAuth client credentials and the authorization code. This creates an SSRF/credential disclosure risk. | 9/10 |
| 2 | 🟠 HIGH | `Python-Service/app/api/validation_routes.py`; `Python-Service/app/api/migration_routes.py` | 227-266; 1431-1472 | Validation session listing exposes staged session IDs across users, and audit downloads do not check session ownership. An authenticated user may access another user's migration records. | 9/10 |
| 3 | 🟠 HIGH | `Python-Service/app/api/crm_routes.py` | 50-75; 126-153; 197-218; 268-291 | OAuth callback state is plain/unsigned and not bound to a single-use server-side nonce or authenticated session. This can permit OAuth authorization to be associated with an unintended user's CRM credentials. | 8/10 |
| 4 | 🟡 MEDIUM | `Python-Service/app/api/migration_routes.py` | 1431-1469 | Audit CSV export writes untrusted record values without neutralizing spreadsheet formula prefixes, which may cause formula execution when a recipient opens the CSV in spreadsheet software. | 8/10 |

## Recommended remediation

1. **Zoho OAuth token exchange:** Ignore the callback's `accounts-server` value. Derive the token host from a trusted, validated region and allowlist supported Zoho regional domains.
2. **Validation session access:** Persist a `session_id` to `user_id` ownership mapping when creating validation sessions. Scope session listings to the caller and authorize each audit download against that mapping; return 404 for unauthorized or unknown sessions.
3. **OAuth state:** Create a cryptographically random, short-lived, single-use state value tied server-side to the initiating user and CRM side. Validate and consume it before exchanging the authorization code.
4. **CSV export:** Neutralize spreadsheet formula prefixes in every exported untrusted cell (including values beginning with `=`, `+`, `-`, or `@`) and test the behavior for the supported spreadsheet applications.

## Remediation status

The four findings have been addressed in the current source:

- Zoho callback token exchanges now use only the region recorded in server-side OAuth state; the callback's `accounts-server` parameter is ignored.
- OAuth state for Salesforce, Zoho, Zendesk, and HubSpot is random, expires after ten minutes, is bound to the provider/user/side, and can be consumed only once.
- Validation session ownership is recorded in the staging database and checked when listing sessions, revalidating, migrating staged records, and downloading audit reports. Legacy sessions without owner metadata fail closed and will not appear in the session list.
- Backend audit/spool CSVs and frontend CSV downloads neutralize headers and cell values that could be interpreted as spreadsheet formulas.

The OAuth state store uses a local SQLite file shared by workers on the same backend host. A deployment with multiple backend hosts must use a shared transactional state store or route each OAuth callback to the host that created the state; a local SQLite file is not a cross-host store.

### Browser session and deployment hardening

The browser no longer receives Supabase access or refresh tokens in JSON or stores them in `localStorage`. The
backend sets host-only HttpOnly session cookies; unsafe browser requests require an allowed `Origin` and a
matching CSRF cookie/header. WebSocket connections use the session cookie and are checked against the configured
origins. Production startup requires exact HTTPS `ALLOWED_ORIGINS`, and production cookies cannot disable Secure.

The production frontend build uses relative API/WebSocket paths behind the included Nginx reverse proxy. Nginx
sets CSP and other browser security headers, applies login/refresh rate limits, and uses an access-log format that
omits query strings and request headers. Legacy browser auth tokens are removed; saved query history and mapping
data are cleared once during upgrade and again at logout.

The Python rate limiter is per process and is not sufficient as the only control for a multi-worker or
multi-replica public deployment. Configure equivalent or stronger limits at the cloud WAF/API gateway and keep
the backend private. Production deployment, TLS termination, live CORS configuration, Supabase policies, and
CRM provider settings still require deployment-specific verification.

## Certification and assurance

This source review cannot confirm ISO 27001 certification or certify that the application is secure. ISO 27001 certification applies to an organization's Information Security Management System (ISMS), its defined scope, and audited operational evidence—not merely to source code. Certification requires independent assessment and evidence for organizational controls such as risk management, access reviews, incident response, asset and supplier management, secure development, monitoring, business continuity, training, and audit processes.

The review observed some positive implementation patterns, including authenticated application routes, user-scoped Supabase history queries, shared-organization run access checks, and resumable migration runs. These are limited code-level observations and do not establish that the associated controls are effective in production.

The following were not assessed: external Supabase policies and configuration, CRM tenant settings, live infrastructure, secrets-management systems, CI/CD controls, production logging and monitoring, backups and recovery evidence, penetration-test results, incident-response readiness, or organizational policies and audit records. The review was read-only and non-intrusive; it did not attempt exploitation or make external service calls. Generated outputs, dependencies, and local data artifacts were excluded.
