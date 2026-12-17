# OWASP ASVS 4.0.3 Level 2: review

**Audience:** security reviewers and engineers. **Reviewed:** 2026-12-11, at Milestone 9 (acceptance criterion
"OWASP ASVS L2 checklist reviewed").
**Scope:** the web app (`frontend`, served by nginx), the REST API, the MCP server, the workers and the database,
as run locally and as defined for Azure in `infra/` (validated, not deployed: ADR-0007).
**How to read it:** requirements are grouped by ASVS chapter. Status is **Met**, **Partial** (met with a stated
limit), **N/A** (the feature does not exist) or **Gap** (not met; listed in §15 with a plan). Requirements identity
providers handle for us are marked *Entra ID*: FactoryPulse stores no passwords. Evidence points at code or tests.
Threat context: [threat-model.md](threat-model.md).

## Summary

| Chapter | Met | Partial | Gap | N/A |
|---|---|---|---|---|
| V1 Architecture | 10 | 2 | 0 | 0 |
| V2 Authentication (the application's share; the rest is Entra ID) | 2 | 0 | 0 | 1 |
| V3 Session management | 6 | 1 | 0 | 2 |
| V4 Access control | 9 | 0 | 0 | 0 |
| V5 Validation, sanitization, encoding | 9 | 1 | 0 | 2 |
| V6 Cryptography | 4 | 0 | 0 | 2 |
| V7 Errors and logging | 8 | 1 | 0 | 0 |
| V8 Data protection | 6 | 1 | 0 | 0 |
| V9 Communications | 3 | 1 | 0 | 0 |
| V10 Malicious code | 3 | 0 | 0 | 0 |
| V11 Business logic | 5 | 0 | 0 | 0 |
| V12 Files and resources | 1 | 0 | 0 | 1 |
| V13 API and web services | 7 | 1 | 0 | 1 |
| V14 Configuration | 12 | 1 | 1 | 0 |
| **Total (rows)** | **85** | **9** | **1** | **9** |

Rows group related requirements where they share one answer (for example 2.10.1–2.10.4). One gap (V14.1.5) and nine partial rows; none is exploitable for cross-tenant access or unapproved actions.

## V1 Architecture, design and threat modeling

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 1.1.2 | Threat modeling for design changes | Met | [threat-model.md](threat-model.md); ADRs in `docs/adr` |
| 1.1.4 | Documented trust boundaries and data flows | Met | threat model §3; doc 01 |
| 1.2.1 | Unique low-privilege OS/service accounts | Met | One managed identity per workload (doc 07 §4); containers run as non-root (api: `fp`, uid 10001; web: `nginx` since M9) |
| 1.2.2 | Authenticated communication between components | Met | Entra tokens to Postgres, Service Bus, Event Hubs, ADX; no shared keys |
| 1.2.3 | Single vetted authentication mechanism | Met | Entra ID only (dev issuer refused in staging/prod) |
| 1.4.1 | Access control enforced at a trusted service layer | Met | `require()` in every domain service; RLS in Postgres beneath it |
| 1.4.4 | Single, well-vetted access control mechanism | Met | One permission catalog (`permissions.yaml`) used by REST, MCP and agents |
| 1.4.5 | Attribute/feature-based access, not role names | Met | Permission keys with ltree scopes (doc 03) |
| 1.5.3 | Input validation at a trusted service layer | Met | Pydantic models in the API |
| 1.7.1 | Common logging format across the system | Met | Structured JSON logs with trace ids (doc 07 §5) |
| 1.11.1 | Business flows documented | Partial | Approval and agent flows in docs 03, 04 and 06; inventory and purchase flows are described per action type rather than as one flow |
| 1.14.6 | No unsupported, insecure or deprecated client-side tech | Partial | React 19 SPA, no plugins; `style-src 'unsafe-inline'` remains (§15) |

## V2 Authentication

FactoryPulse delegates authentication to **Microsoft Entra ID** (OIDC, PKCE via MSAL in the browser; OAuth for MCP
clients). Password storage, credential recovery, MFA, lockout and authenticator lifecycle (V2.1–V2.8) are Entra ID's,
configured in the customer's tenant. What the application itself must do:

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 2.2.1 | Anti-automation on authentication | Met | Entra ID; plus API rate limits per IP before authentication (M9) |
| 2.10.1–2.10.4 | Service credentials not hard-coded; no default passwords | Met | Managed identities; Postgres local auth disabled in Azure; local-only defaults in `docker-compose.yml`; gitleaks on history |
| 2.5.x / 2.7.x | Recovery, out-of-band | N/A | Entra ID |

## V3 Session management

Sessions are bearer tokens (Entra access tokens), not cookies.

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 3.1.1 | No session tokens in URLs | Met | `Authorization` header only; the SSE stream uses `fetch` streaming for that reason (`frontend/src/live.tsx`) |
| 3.2.x | Cookie-based session binding | N/A | No cookies |
| 3.3.1 | Logout invalidates the session | Partial | The client discards tokens and calls Entra logout; an access token stays valid until it expires (Entra default ~1 h). Disabling a user takes effect at once (principal reloaded per request) |
| 3.3.2 | Re-authentication after a period | Met | Entra token lifetime and refresh policy |
| 3.4.x | Cookie attributes | N/A | No cookies |
| 3.5.1 | Users can revoke OAuth grants | Met | Entra ID (My Apps / admin consent) |
| 3.5.2 | Session tokens, not static API secrets | Met | Short-lived JWTs; no API keys |
| 3.5.3 | Stateless tokens use signatures and are validated | Met | RS256, issuer, audience, expiry required (`auth/tokens.py`, `tests/unit/test_tokens.py`) |
| 3.7.1 | Re-authorization for sensitive actions | Met | Approvals need a second person; decisions need If-Match and Idempotency-Key |

## V4 Access control

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 4.1.1 | Enforced on a trusted service layer | Met | Domain services + RLS |
| 4.1.2 | Attributes cannot be manipulated by users | Met | Grants loaded from the database per request; tenant from the token's user, not from input |
| 4.1.3 | Least privilege | Met | Doc 03 matrix, checked by `test_matrix_conformance.py`; agents get user ∩ allow-list |
| 4.1.5 | Fails securely | Met | Unknown permission → deny; RLS with no tenant context returns nothing (`test_rls.py::test_no_context_sees_nothing`) |
| 4.2.1 | Protection against IDOR | Met | RLS + 404 for foreign ids (`test_cross_tenant_api.py`, 263 security tests) |
| 4.2.2 | Anti-CSRF | Met | No ambient credentials (bearer header, no cookies); CORS limited to configured origins |
| 4.3.1 | Admin interfaces use appropriate authentication | Met | Same Entra auth plus permission checks; platform functions require `is_platform_admin` |
| 4.3.2 | Directory browsing off; no metadata exposed | Met | nginx serves the built app only; `server_tokens off` |
| 4.3.3 | Additional authorization for high-value operations | Met | Separation of duties on approvals (service + database trigger); break-glass is read-only, time-boxed, notified and audited |

## V5 Validation, sanitization and encoding

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 5.1.1 | HTTP parameter pollution | Met | FastAPI typed parameters |
| 5.1.2 | Mass assignment | Met | `extra="forbid"` on write models |
| 5.1.3 | Positive input validation | Met | Pydantic types, lengths, patterns, enums |
| 5.1.4 | Structured data strongly typed | Met | Same; CloudEvents payloads validated against JSON Schemas (`schemas/`) |
| 5.1.5 | URL redirects only to allow-listed destinations | Met | Notification links are server-built relative paths; no open redirect endpoint |
| 5.2.1 | Untrusted HTML sanitized | Met | React escapes output; no `dangerouslySetInnerHTML` |
| 5.2.5 | Template injection | N/A | No server-side templates |
| 5.2.6 | SSRF | Met | No user-supplied URLs are fetched; outbound hosts are configuration |
| 5.3.3 | Context-aware output escaping (XSS) | Met | React; CSP `script-src 'self'` (by `default-src`) |
| 5.3.4 | Parameterized queries | Met | Bound parameters throughout; 24 reviewed `noqa: S608` compose fixed fragments only |
| 5.3.7 | LDAP/OS command injection | N/A | None |
| 5.5.x | Deserialization | Partial | JSON only (no pickle/YAML from users). `orjson` advisories unfixed upstream, not reachable (§15) |

## V6 Stored cryptography

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 6.2.1 | Crypto modules fail securely | Met | PyJWT/cryptography; validation errors → 401 |
| 6.2.2 | Industry-proven algorithms | Met | RS256 tokens; SHA-256 audit hash chain; TLS by Azure |
| 6.3.1 | Random values from a CSPRNG | Met | UUIDv4/v7 from `os.urandom`/`uuid`; `random` only in simulation and jitter (5 reviewed `noqa: S311`) |
| 6.4.1 | Key management | Met | No application-managed keys in Azure: Entra signs tokens; Key Vault for the few secrets (doc 07) |
| 6.1.x | Regulated data encrypted at rest | N/A | No regulated personal data; Azure storage and Postgres encrypt at rest by default |
| 6.2.5 | Insecure modes/padding | N/A | No application-level encryption |

## V7 Error handling and logging

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 7.1.1 | No credentials or session tokens in logs | Met | Tokens never logged; request logging records method, path, status |
| 7.1.2 | No other sensitive data in logs | Partial | No prompts or PII by default; the break-glass WARNING line includes the ticket and organization ids (by design, for the alert) |
| 7.1.3 | Security events logged | Met | Denials audited and counted; break-glass, dead-letter actions, role changes, decisions audited |
| 7.1.4 | Enough detail to investigate | Met | Actor, action, resource, outcome, request and trace ids |
| 7.2.1 | Authentication decisions logged | Met | 401s in request logs; Entra sign-in logs |
| 7.2.2 | Access control failures logged | Met | `audit.record_denial` (separate transaction) |
| 7.3.1 | Log injection prevented | Met | JSON-encoded structured logs |
| 7.3.3 | Logs protected from modification | Met | Audit hash chain; Log Analytics is append-only for workloads |
| 7.4.1 | Generic error messages | Met | RFC 9457 problem details; unhandled errors → 500 without stack traces |

## V8 Data protection

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 8.1.1 | Sensitive data not cached by intermediaries | Met | `Cache-Control: no-store` on the app shell, `config.js` and API JSON |
| 8.1.2 | Server-side cached data protected | Met | No shared caches across tenants |
| 8.2.1 | Anti-caching headers on sensitive data | Met | As above |
| 8.2.2 | Browser storage holds no sensitive data | Partial | Dev mode keeps its token in `sessionStorage`; Entra mode uses MSAL's cache (session storage). Cleared on logout |
| 8.3.1 | Sensitive data in headers/body, not the URL | Met | Ids in paths only; no tokens in query strings |
| 8.3.4 | Inventory of sensitive data | Met | Threat model §1; doc 02 |
| 8.3.5 | Access to sensitive data audited | Met | Writes audited; break-glass reads audited per request |

## V9 Communications

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 9.1.1 | TLS for all client connections | Met (Azure) | Container Apps ingress HTTPS only; HSTS header (M9). Locally HTTP on localhost |
| 9.1.2 | Strong TLS configuration | Met | Azure-managed TLS 1.2+ |
| 9.2.2 | TLS to backends | Met | Postgres `sslmode=require`; Azure SDKs use HTTPS/AMQPS |
| 9.2.1 | Trusted certificates for backend connections | Partial | Azure-managed; nginx → API traffic stays inside the Container Apps environment over HTTP |

## V10 Malicious code

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 10.3.1 | Integrity of updates | Met | Images signed with SLSA provenance (`build.yml`); deploy by digest/tag through Terraform |
| 10.3.2 | Dependencies from trusted sources, scanned | Met | Lock files (`uv.lock`, `package-lock.json`); pip-audit, npm audit, Trivy (`security.yml`, `build.yml`) |
| 10.2.x | No backdoors, time bombs | Met | CodeQL (Python, TypeScript, Actions) on every PR |

## V11 Business logic

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 11.1.1 | Steps processed in order | Met | Approval state machine enforced by database triggers (`approval_status_transition`) |
| 11.1.2 | Realistic human timing / anti-automation | Met | Rate limits; agent-run limit per user |
| 11.1.3 | Limits per user or action | Met | Per-user and per-org buckets; agent budgets per org |
| 11.1.4 | Anti-automation for excessive calls | Met | 429 with Retry-After; MCP tool limits |
| 11.1.5 | Business logic limits and validation | Met | Separation of duties; expiry of approvals; executor re-checks approval state |

## V12 Files and resources

The application accepts no file uploads and serves no user files (knowledge documents are seeded, not uploaded).

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 12.5.1 | Web tier serves only allowed file types | Met | nginx serves the built `dist/` only |
| 12.1–12.4, 12.6 | Uploads, file execution, SSRF via files | N/A | No uploads |

## V13 API and web services

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 13.1.1 | Same encoding/parsers across components | Met | JSON (UTF-8) everywhere |
| 13.1.3 | No sensitive data in API URLs | Met | |
| 13.1.4 | Authorization at URI and resource level | Met | `require()` with the resource's scope path |
| 13.1.5 | Requests with unexpected content types rejected | Met | FastAPI JSON bodies; 422 otherwise |
| 13.2.1 | Only allowed HTTP methods | Met | Explicit routes; others 405 |
| 13.2.2 | JSON schema validation | Met | OpenAPI contract (`contracts/openapi.json`, drift-checked in CI) |
| 13.2.3 | CSRF protection for RESTful services | Met | Bearer header only |
| 13.2.6 | Content-Type headers correct | Partial | `application/json` and `application/problem+json`; the SSE endpoint uses `text/event-stream` |
| 13.3.x / 13.4.x | SOAP, GraphQL | N/A | |

## V14 Configuration

| ID | Requirement (short) | Status | Evidence |
|---|---|---|---|
| 14.1.1 | Secure, repeatable builds | Met | Multi-stage Dockerfiles; lock files; CI builds |
| 14.1.5 | Integrity of production configuration verified | Gap | Terraform is validated and scanned (Checkov) but drift detection needs a deployed environment (§15) |
| 14.2.1 | Components up to date | Met | Dependabot-style audits weekly (`security.yml` schedule); `apk upgrade` in images |
| 14.2.2 | Unneeded features removed | Met | Dev sign-in disabled outside development; slim images |
| 14.2.3 | External assets via SRI or self-hosted | Met | All assets self-hosted; CSP `default-src 'self'` |
| 14.3.2 | Debug modes off in production | Met | Settings validators; FastAPI `debug=False` |
| 14.3.3 | No version information in headers | Met | `server_tokens off`; no `Server` version from uvicorn in Azure (proxy) |
| 14.4.1 | Content-Type with charset | Met | |
| 14.4.3 | CSP | Partial | Present on every response; `style-src 'unsafe-inline'` (§15) |
| 14.4.4 | X-Content-Type-Options: nosniff | Met | Every response (fixed in M9: the app shell was missing all security headers) |
| 14.4.5 | HSTS | Met | Added in M9 |
| 14.4.6 | Referrer-Policy | Met | `no-referrer` |
| 14.4.7 | Framing restricted | Met | `frame-ancestors 'none'`, `X-Frame-Options: DENY` |
| 14.5.3 | CORS origin allow-list | Met | `cors_origins` setting (`FP_CORS_ORIGINS`); break-glass header explicitly allowed |

## 15. Findings and follow-ups

| Item | Status | Plan |
|---|---|---|
| Security headers missing on the SPA shell (`/`, deep links), `config.js` and assets: nginx dropped server-level `add_header` in locations with their own | **Fixed in M9** | Headers moved to an include used in every location; e2e test asserts them |
| Web container ran nginx as root (Trivy AVD-DS-0002) | **Fixed in M9** | `USER nginx`, writable paths limited to config, cache and pid |
| V14.1.5 configuration drift | Gap | `deploy.yml` plans before apply; add a scheduled `terraform plan -detailed-exitcode` once an environment exists (tier B, M11 decision) |
| `style-src 'unsafe-inline'` | Partial | Move inline styles to classes, then drop it; low risk while no user HTML is rendered |
| `orjson` PYSEC-2026-4403…4406 | Accepted, triaged | Not reachable (LangSmith upload, LangGraph remote client unused); ignore list in `security.yml`; remove when fixed |
| Rate limits per replica | Partial (V11) | Exact limit for agent runs; WAF rate rules in tier C |
| Access tokens live until expiry after logout (V3.3.1) | Partial | Entra token lifetime policy; user disable is immediate |
| Trivy AVD-DS-0031 on `FP_AUTH_MODE` | False positive | `.trivyignore` with reason |
| Trivy CVE-2026-38754, busybox in the web image (M11) | Accepted until 2027-01-15 | Fixed upstream (r33) but not yet in Alpine v3.24's repository; time-limited `.trivyignore` entry with the reason. The image scan now honours `.trivyignore`, and a daily `PATCH_DAY` build argument stops a cached package-upgrade layer from hiding new fixes |
| gitleaks: Azurite emulator key in history | False positive | Allowed by value in `.gitleaks.toml`, with the reason (fingerprints until M11, which rewrote the commit hashes) |
