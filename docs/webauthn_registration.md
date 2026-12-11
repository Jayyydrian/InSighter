# WebAuthn registration foundation

This is a **dev-only WebAuthn registration spike**, not a login feature. It is
browser-based and fixed to origin `http://localhost:5051` and RP ID `localhost`;
it fails when the desktop launcher selects another port. It has no sign-in or
assertion-verification flow and no PyQt desktop integration. Password login
remains unchanged. This work does not claim liveness or spoof resistance for
the separate custom face-authentication proof of concept.

## Development-only configuration

The approved development relying-party ID and origin are fixed in the
application:

- RP ID: `localhost`
- Exact origin: `http://localhost:5051`
- Authenticator attachment: platform
- User verification: required
- Challenge lifetime: five minutes
- Attestation conveyance: `none`

The registration routes are disabled unless
`INSIGHTER_WEBAUTHN_ENABLED=1` is set. Requests also fail closed unless served
with host `localhost:5051` and, for mutations, the exact approved `Origin`.
The desktop backend's alternate-port behavior therefore disables registration
when port 5051 is occupied. No production domain, RP ID, origin, or deployment
settings are configured.

The base application and test dependencies do not include the WebAuthn
implementation package. Install `requirements-webauthn.txt` only in an
environment that explicitly needs to exercise the development registration
spike. The app imports the WebAuthn route module only when
`INSIGHTER_WEBAUTHN_ENABLED=1`.

To try the development registration page, first use a disposable development
database, initialize the application's normal schema, and apply the additive
WebAuthn migration explicitly:

```powershell
$env:INSIGHTER_WEBAUTHN_ENABLED = "1"
$env:INSIGHTER_DB_PATH = "C:\path\to\disposable-dev.db"
python -m webauthn_auth.migrate --db $env:INSIGHTER_DB_PATH --confirm-default-db
```

The migration command refuses the configured or legacy database path unless
`--confirm-default-db` is supplied. Do not use that override with a production
database. Open `http://localhost:5051/webauthn/register` in a browser after
starting the backend with the same environment. A port change is deliberately
not configurable in the WebAuthn origin policy.

## Registration and credential lifecycle

The browser page signs in through the existing password login route, then
requests registration options with the current password and an explicit
consent flag. The backend binds a random challenge and one-time transaction to
the current account and opaque server-side session. The response verifier
checks the challenge, exact origin, RP ID, user presence, and required user
verification. Challenges are atomically consumed before response verification,
so malformed, expired, or failed responses cannot be retried.

Only the credential ID, public key, signature counter, and lifecycle
timestamps are stored. Private authenticator keys, biometric material, raw
registration responses, attestation objects, and assertion payloads are not
stored. Registration and revocation require password reauthentication, explicit
registration consent, CSRF validation, exact-origin checks, and per-IP and
per-account, process-local rate limits for the single-process desktop backend.
Credential listing and revocation are limited to the currently authenticated
account. Revocation is retained as lifecycle metadata and does not delete the
public key record.

Schema version 1 is additive. It creates a migration ledger, public credential
records, and short-lived registration transactions. The application does not
automatically migrate the configured database. Test migrations use disposable
databases; the command-line migration requires an explicit database path.

## Limitations and next work

Registration is not an authentication factor until assertion verification,
account/session integration, desktop handoff, recovery, and credential
lifecycle policy are implemented and reviewed. There is no production
configuration, no credential recovery workflow, and no support promise for
authenticators beyond the platform-authenticator development path. Do not
disable password login or treat registration success as evidence of
production readiness.

The registration interface and tests use synthetic credentials. Before any
production deployment, owners must approve an HTTPS origin and RP ID, define
deployment and recovery policy, and review the complete authentication and
desktop handoff design.
