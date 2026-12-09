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

## Certification and assurance

This source review cannot confirm ISO 27001 certification or certify that the application is secure. ISO 27001 certification applies to an organization's Information Security Management System (ISMS), its defined scope, and audited operational evidence—not merely to source code. Certification requires independent assessment and evidence for organizational controls such as risk management, access reviews, incident response, asset and supplier management, secure development, monitoring, business continuity, training, and audit processes.

The review observed some positive implementation patterns, including authenticated application routes, user-scoped Supabase history queries, shared-organization run access checks, and resumable migration runs. These are limited code-level observations and do not establish that the associated controls are effective in production.

The following were not assessed: external Supabase policies and configuration, CRM tenant settings, live infrastructure, secrets-management systems, CI/CD controls, production logging and monitoring, backups and recovery evidence, penetration-test results, incident-response readiness, or organizational policies and audit records. The review was read-only and non-intrusive; it did not attempt exploitation or make external service calls. Generated outputs, dependencies, and local data artifacts were excluded.
