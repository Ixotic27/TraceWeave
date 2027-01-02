# TraceWeave online

The account screen has distinct sign-in and registration modes, password
visibility, and registration password confirmation. Model availability and
version are reported in Render startup logs; inference remains CPU-based on
the free host, using the artifact trained on the development laptop's GPU.

Deployed 21 September 2026: https://traceweave.onrender.com

- Render service: `srv-daokffrtqb8s73fn4340`, Singapore, **Free**.
- Supabase project: `dlyxamexvbewnniwaime`, existing **Free** organization.
- Render reported the initial deployment live; the public sign-in page loaded
  without browser errors. The Auth Site URL now points to the live HTTPS address.
- Authenticated upload/save on the live service still needs the owner's first
  account sign-in. No sample records or user accounts were seeded for deployment.

Render Free runs the website, parser and saved GPU-trained field model. Supabase
Free provides authentication and durable private workspaces. No local server or
paid model API is needed. Training remains GPU-only on the development laptop;
online inference uses the small JSON weights on Render's CPU.

## Deployment

1. Apply `supabase/migrations` to the dedicated TraceWeave project.
2. Deploy `main` with `render.yaml`, explicitly keeping the **Free** instance.
3. Set `SUPABASE_PUBLIC_KEY` to the project's publishable/anon key. No service
   secret or database password is required on Render. `SUPABASE_URL` is in the
   blueprint; Render supplies `PORT` and `RENDER_EXTERNAL_HOSTNAME`.
4. Set Supabase Auth's Site URL to the resulting HTTPS Render address.
5. Create an account, confirm the email, and sign in. Supabase's default email
   service restricts delivery to project team addresses; broader registration
   requires an email provider. Until configured, this is an owner-access service.

## Storage and security

Each authenticated Supabase user owns one workspace. RLS permits only their row.
The save RPC derives ownership from `auth.uid()`, never browser input. It commits
the complete snapshot with a compare-and-swap revision. Originals (base64), all
result revisions, source contracts, activity, and recent operation receipts are
retained. A success response is sent only after Supabase accepts the save.
Users can delete their active workspace from the UI. The owner-scoped delete RPC
checks the current revision under the same advisory lock as saves, removes the
workspace row, and clears the in-memory cache. The account remains active.

The server uses request-local in-memory SQLite engines; Render's ephemeral disk
is never primary storage. The bounded cache stores snapshots and checks their
remote revision on reads; its size is bounded by serialized snapshot size.
Restarts and deployments reconstruct from
Supabase. Conflicting saves fail with a refresh message. The most recent 256
operation IDs are persisted for replay deduplication; API clients must reuse
their ID for retries. The website never automatically resubmits an uncertain
upload and tells users to refresh before retrying.

Supabase validates the login token on each request. The token is in a Secure,
HttpOnly, SameSite=Strict cookie, expires after at most one hour, and is never
returned to JavaScript. Sign-out clears it; users sign in again after expiration.
POST requires the exact HTTPS Origin and Host. No passwords, keys, or log content
are printed in request logs. Local `python -m traceweave.server` remains isolated
on loopback with optional explicit cloud export; existing local logs are never
copied into the online service automatically.

`/healthz` is a dependency-independent liveness probe. `/readyz` checks the
Supabase Auth and REST API health endpoints, with a short timeout and a
15-second cached result; it returns HTTP 503 when either dependency is
unavailable. The readiness response does not expose credentials or workspace
data. Render continues to use `/healthz` so a temporary Supabase outage does not
cause application restarts; external uptime monitoring can check `/readyz`.

Hosted requests also emit structured JSON access logs with route labels, status
class, and duration; request bodies, source IPs, and account identifiers are
excluded. Dependency availability and latency, uptime, and Linux process RSS
are aggregated in memory and reset on restart. `/internal/metrics` returns
these aggregates only when `TRACEWEAVE_METRICS_TOKEN` is configured and supplied
as a Bearer token. Generate a unique secret for this setting; without it the
endpoint remains disabled. Metrics are operational aids, not durable
time-series monitoring or alerts.

## External uptime alerts

Configure an independent HTTP monitoring provider against the public Render
hostname. Use separate monitors so process failures and dependency failures are
distinguishable:

| Monitor | Request | Healthy response | What it detects |
| --- | --- | --- | --- |
| Process liveness | `GET https://traceweave.onrender.com/healthz` | HTTP 200 and `{"status":"ok"}` | The hosted process can answer requests |
| Dependency readiness | `GET https://traceweave.onrender.com/readyz` | HTTP 200 and `{"status":"ready"}` | Supabase Auth and REST endpoints respond |

Start with a 10-second request timeout, alert after two or three consecutive
failures, and send recovery notifications after the monitor sees successful
checks again. Route alerts to an actively monitored email address; test the
provider's notification path before relying on it. Both probes are intentionally
unauthenticated and return no workspace data. Do not put the metrics bearer
token in an uptime monitor; `/internal/metrics` is not a health probe.

The Render Free plan sleeps when idle. Frequent monitoring requests can keep it
awake, while checks during a cold start can time out. If keeping the free
service asleep is preferred, use a longer interval and a grace period suitable
for cold starts. These probes do not provide historical dashboards, alert
delivery guarantees, or backup monitoring; those depend on the selected
provider and its plan. Render remains configured to use `/healthz` as its
health-check path so a temporary Supabase outage does not trigger restarts.

## Recovery and restore drill

Hosted workspace snapshots include original bytes, result revisions, contracts,
audit activity, and idempotency receipts. The application can reconstruct a
workspace from a saved snapshot, and the test suite verifies that round trip.
This is restart recovery from the existing Supabase row, **not an independent
backup**. The normal NDJSON export is not restorable: it omits raw bytes and
workspace history. Render's disk is ephemeral, and the current Free Supabase
setup does not provide a separate application-managed backup or restore path.
Until one is configured and tested, assume loss of the Supabase project can mean
loss of hosted workspaces.

Before relying on hosted data, select a backup mechanism and define its recovery
point and recovery time objectives. Verify current Supabase plan capabilities;
if they do not meet those objectives, upgrade or build a separately secured
workspace backup/restore feature. Do not treat an ordinary record export as a
full workspace backup.

Safe pre-production drill (use a disposable test account and synthetic logs):

1. Upload a synthetic record, approve its field mapping, and confirm the
   original-content check succeeds.
2. Restart or redeploy the hosted service without deleting the Supabase
   workspace.
3. Sign back in and confirm the record, normalized revision, mapping contract,
   audit entry, processing history, and original-byte download are present.
4. Run the original-content verification again and check `/healthz` and
   `/readyz`.
5. Record the elapsed recovery time and any missing state. Do not use the
   destructive workspace-delete action as a restore test.

This drill verifies application restart recovery only. A real database restore
must be exercised separately using the selected backup provider's documented
procedure, ideally in a staging project. After that restore, restart the app to
clear its in-memory cache, check readiness, and repeat the data-integrity
validation before reopening access.

## Free-service limits

- 1,000 logs per workspace; 2 MB per upload; 8 MB of complete workspace history.
- 128 MB aggregate logical workspace storage, leaving headroom in Supabase Free.
- Four simultaneous server requests; at most eight cached snapshots and 8 MB
  total serialized cache data. This supports bounded file ingestion and review,
  not billion-event production throughput.
- Free Render sleeps when idle; the first visit can take time to wake up.
- Free Supabase quotas and inactivity policies apply. Export important records
  regularly; application persistence is not an independent disaster backup.
- No automatic GPU retraining, live syslog listener, shared workspace editing,
  or self-service password recovery UI in this release.

Primary references: [Render Free](https://render.com/docs/free),
[Render blueprint](https://render.com/docs/blueprint-spec),
[Supabase Auth](https://supabase.com/docs/guides/auth/passwords),
[Supabase RLS](https://supabase.com/docs/guides/database/postgres/row-level-security).
