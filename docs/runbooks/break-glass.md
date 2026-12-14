# Runbook: break-glass access to a customer organization

**Audience:** FactoryPulse platform administrators (support and on-call), and customer organization administrators who
want to know what this access is and how to stop it.
**Built in:** Milestone 9. Code: `backend/src/factorypulse/domain/break_glass.py`; table `break_glass_sessions`
(migration 0009); web pages *Platform → Break-glass access* and *Administration → Audit log*.

## 1. What it is

Platform administrators can manage organizations, but they cannot see inside a customer's tenant: Postgres row-level
security keeps every tenant's rows invisible to other tenants, and the platform role grants no tenant data permissions
(doc 03). Break-glass is the one controlled exception, for support cases that need a look at a customer's data.

A break-glass session:

| Property | Value |
|---|---|
| Who can open one | A platform administrator (`users.is_platform_admin`), never into their own organization |
| What it grants | The **Auditor** role at organization scope: read everything an auditor can read. **No writes**: creating, approving, executing or changing anything returns 403 |
| How long | 15 minutes to 4 hours, chosen at the start (the database refuses longer). It ends early when the admin or the customer ends it |
| How many | One open session per administrator and organization |
| What it needs | A reason (20–1000 characters, shown to the customer) and a ticket reference |
| Who is told | Every user in the organization who can remove role assignments (organization administrators) gets a HIGH in-app notification at the start |
| What is recorded | `break_glass.start` and `break_glass.end` in **both** the customer's and the platform's audit chains; one `break_glass.access` event in the customer's chain **for every API request** made under the session (method and path), written even if the request fails |
| Alerting | Each start writes a WARNING log line, `break-glass session opened`, and the `fp.security.break_glass` metric. The Azure Monitor alert `break-glass` (severity 1) fires on the log line (`infra/modules/observability`) |

## 2. When to use it

Use it only when **all** of these hold:

1. A customer has asked for help, or a production incident needs a look at a specific tenant's data, and there is a
   ticket for it.
2. The question cannot be answered from platform-level views: System monitoring, App Insights, or the customer
   sharing a screen or an export.
3. Read access is enough. Break-glass cannot change data. Changes go through the customer's own users, or through a
   reviewed migration or script run by the owner with the customer's written approval.

Do not use it for curiosity, for routine reporting, or to work around a customer administrator who is unavailable
for something that can wait.

## 3. Procedure (platform administrator)

1. Sign in with your platform administrator account and open **Platform → Break-glass access**.
2. Choose the organization, write the reason as the customer will read it ("Ticket SUP-2041: dashboard shows no data
   for Joliet line 1 since 06:00; checking telemetry and incidents"), enter the ticket, and pick the shortest duration
   that will do (default 1 hour, maximum 4).
3. Select **Open break-glass session**, then **Act in organization**. A red banner stays at the top of every page
   while you act inside the customer's organization; it shows the organization and when the session expires.
4. Look only at what the ticket needs. Every page you open is recorded in the customer's audit log.
5. When done, select **End session** in the banner (or **End** on the break-glass page). Do not leave a session to
   expire if you are finished.
6. Write in the ticket what you looked at and what you found. Include the session id; the customer can see it.

**Through the API**, for scripted diagnostics:

```http
POST /api/v1/platform/break-glass          (as the platform admin; body: organization_id, reason, ticket, duration_minutes)
GET  /api/v1/machines                      X-FP-Break-Glass: <session id>   → read-only, audited
POST /api/v1/break-glass-sessions/{id}/end (without the header)
```

The header is honoured only for the platform administrator who opened the session, and only while it is open. Any
other caller gets 403.

## 4. For customer organization administrators

* You are notified when a session opens. Open **Administration → Audit log**: the *Platform break-glass access* card
  lists every session with its ticket, reason, start time and status. The administrator shows as "Platform admin":
  their user record belongs to the platform organization, which your tenant cannot read. Their user id is on every
  audit event, and the platform's own audit chain names them; quote the ticket to FactoryPulse support to find out
  who it was.
* **End now** on that card closes an active session immediately. Ending a session needs the permission to remove role
  assignments (organization administrators have it). The platform administrator's next request is refused.
* Filter the audit log on `break_glass.*` to see each request made under a session.

## 5. Verification and drills

* Automated: `backend/tests/integration/test_hardening.py` (start rules, read-only enforcement, audit in both chains,
  notification, tenant visibility, ending by the tenant, expiry) and
  `backend/tests/security/test_cross_tenant_api.py::test_hardening_endpoints_are_isolated`.
* Manual drill (quarterly, or after changes to authorization): open a 15-minute session into a demo organization,
  confirm the banner, confirm that a write fails with 403, confirm the customer's org admin sees the notification and
  the session card, end it from the customer side, and confirm the alert fired in Azure Monitor (tier B/C) or the
  WARNING line appeared in the API logs (local).

## 6. If something goes wrong

| Situation | Action |
|---|---|
| A session was opened without a ticket or for the wrong organization | End it at once. Record the mistake in the ticket system. The audit events stay: they cannot be deleted (hash chain) |
| A customer reports access they did not expect | Look up the session in their audit log (`break_glass.start` details carry the ticket); answer with the ticket and what was viewed (`break_glass.access` events) |
| A platform administrator account may be compromised | Disable the user (*Administration → Users*, platform organization). Open sessions die with the account: a disabled user is refused before the break-glass header is even read
(`load_principal`), and removing `is_platform_admin` has the same effect (`break_glass.resolve` requires it). Then review `break_glass.*` events in every organization for the account's id |
| The alert did not fire | Check the scheduled query rule `alert-<prefix>-break-glass` is enabled and the API's logs reach the workspace (App Insights `AppTraces`) |
