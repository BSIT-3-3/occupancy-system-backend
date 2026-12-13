# DEV-PROV-03.1 — Device Management provisioning API

> Historical phase report. For the current EM1-only workflow, see
> [development-daily-workflow.md](development-daily-workflow.md).

This phase exposes the DEV-PROV-02 service through the existing Device
Management blueprint. It does not apply migration `d2a7c1e9f405` to `dbrooms`,
provision a development device, enable physical onboarding, or connect dynamic
devices to the Bridge or Node Simulator. Existing reporting and ordinary
server startup continue with the feature gates off.

## Configuration and deployment order

`DEVICE_PROVISIONING_API_ENABLED=1` explicitly exposes the routes below.
`DEVICE_DYNAMIC_CREDENTIALS_ENABLED=1` switches devices with a provisioning
profile or credential rows to the active database HTTP hash. Both default to
off. Configure `DEVICE_PROVISIONING_SECRET_DIR` to a private path such as
`.simulator/device-secrets` before enabling the API. The `.simulator/` directory
is gitignored. The directory adapter creates private files and removes
inherited Windows ACLs and common broad group grants before writing secrets.
A failure to set permissions fails the operation. Pre-existing directories
still need an administrator review for any other explicit ACL grants. The
store is for simulated devices only. Do not put it
under a web-served or shared folder. Back it up together with the development
database; a lost bundle cannot be reconstructed from its database hash.

Migration `d2a7c1e9f405` must be deployed before either feature gate is
enabled. This phase leaves both gates off in the normal development server.
Physical onboarding requires a separate key manager, configuration channel,
firmware proof, and review. No route accepts `PHYSICAL` enrollment.

## API contracts

All paths are under the existing Device Management blueprint. Administrative
routes require an active ADMIN JWT and its live session. Bodies must be JSON
objects with only the listed fields. Responses follow the existing JSON
success/error shape. Validation errors use 400, missing records 404, lifecycle
or idempotency conflicts 409, unavailable configuration 500 or 503, and
authentication/authorization failures 401/403. The rate limiter applies to
all routes; proofs have a separate six-per-minute route limit and a three
failed-attempt challenge limit.

| Method and path | Request | Result |
| --- | --- | --- |
| `GET /devices/{device_id}/provisioning` | None | Identity, room, kind, registration status, enrollment stage, radio address, active credential versions, verification booleans, missing requirements, conflict reasons, device EM1 eligibility, and available actions. No raw key material. |
| `POST /devices/{device_id}/enrollments` | `Idempotency-Key`; `{"device_kind":"SIMULATED"}` | Starts or replays an ENROLL operation. A new operation durably stores REQUESTED, then stages external keys and returns the non-secret enrollment snapshot. |
| `POST /devices/{device_id}/credentials/rotate` | `Idempotency-Key`; `{}` | Starts or replays a ROTATE operation. The old active versions remain in use until verified activation. |
| `POST /devices/{device_id}/enrollments/{id}/resume` | None | Retries only a matching REQUESTED operation with its original secret reference. |
| `POST /devices/{device_id}/enrollments/{id}/configuration` | `{"reference":"trusted delivery reference"}` | Records an out-of-band configuration event. This is not authentication proof. The external bundle must still exist. Replaying the same reference is idempotent. |
| `POST /devices/{device_id}/enrollments/{id}/challenges` | `{"purpose":"HTTP"}` or `RADIO` | Returns a one-use, 60-second challenge ID, nonce, purpose, and expiry. A new challenge invalidates the previous open challenge for that purpose. |
| `POST /devices/{device_id}/enrollments/{id}/proofs` | `{"challenge_id":"...","nonce_hex":"...","proof_hex":"..."}` | No ADMIN JWT is required: possession of the staged HTTP or radio secret, proven by the HMAC bound to device, enrollment, purpose, and nonce, authenticates this request. Returns `verified`, stage or rejection reason. A cross-device, expired, invalidated, or replayed challenge cannot verify. This route is intended for a trusted simulator adapter in DEV-PROV-03.2, not a desktop action. |
| `POST /devices/{device_id}/enrollments/{id}/activate` | None | After both distinct proofs, atomically activates the staged versions, retires old versions, and sets REGISTERED. Replaying ACTIVE is idempotent. |
| `POST /devices/{device_id}/enrollments/{id}/cancel` | `{"reason":"..."}` | Cancels an incomplete operation and invalidates its open challenges. Preserves the address, old active credentials, audit and secret bundle. Replaying CANCELLED is idempotent. |
| `POST /devices/{device_id}/credentials/revoke` | `{"reason":"..."}` | With no open enrollment or unresolved exposure, retires active credential metadata and deactivates reporting. Replaying an already revoked state does not create a new audit event. |

Administrative endpoints never return HTTP keys, radio keys, secret references,
credential hashes, or private bundle paths. The proof endpoint never echoes
the submitted proof. Audit events record the administrator and non-secret
operation metadata. A proof rejection records only its purpose and fixed
verifier label.

## Registration and lifecycle compatibility

The existing `POST /devices` still creates REGISTERED devices because the
current WinForms client expects immediate reporting after registration.
This does **not** make them EM1 eligible. Changing the default to PENDING
requires coordinated desktop behavior in DEV-PROV-04. Existing registered
legacy devices continue using their `.env` HTTP keys while dynamic lookup is
disabled, and devices without provisioning metadata can still use that
fallback after it is enabled. A device with any provisioning profile or
credential history cannot authenticate through `.env` fallback while dynamic
lookup is enabled; only its ACTIVE database hash is accepted. This can pause
legacy reporting during staging, so onboarding existing registered devices
needs a planned test window and a trusted simulator configuration handoff.

When provisioning or dynamic authentication is enabled, ordinary PUT/PATCH
cannot change a provisioned device's registration status or room assignment.
Only verified activation changes status to REGISTERED. Existing DELETE uses
the revocation service for provisioned devices, so it cannot leave active
credentials behind. A legacy device without a profile keeps the previous
Device Management behavior. Reprovisioning an already revoked device and
device replacement remain separate reviewed workflows.

## Recovery and safeguards

A REQUESTED operation can be resumed under its original actor/key/fingerprint.
An incomplete operation with a missing or corrupted staged bundle cannot
advance through configuration or activation. Status reports
`SECRET_BUNDLE_UNAVAILABLE`; the administrator can cancel and start a new
operation with a new idempotency key. Cancellation retires staged metadata but
does not erase prior material or reallocate a possibly exposed radio address.
The replacement operation reuses that reserved address and increments both
credential versions. A replay of the cancelled key returns the cancelled
operation, never new material.

Device-first locks and the existing LEGACY/EM1 exposure guard apply to
enrollment, issuance, verification, activation, cancellation, and revocation.
Unresolved emergency reservations and historical LEGACY blockers remain
untouched. Database unique indexes enforce one open enrollment, one active
HTTP version, one active radio version, and one open challenge per purpose.
The status projection's `em1_eligible` describes device-level prerequisites
and exposure; it does not enable the publication route. Simulation publication
still has its own explicit runtime gate.

## DEV-PROV-03.2 handoff

The dynamic Bridge and Node Simulator adapter must discover only activated
simulated devices, receive routing and HTTP credentials through a protected
channel, and submit the HMAC proof for staged configuration. The Bridge must
not receive raw radio keys. The simulator must retain its per-device alert,
deduplication, STOP tombstone, and pending-report state across restarts. The
adapter must not infer activation from configuration issuance. Existing
legacy manifest and static simulator paths remain intact until that phase is
verified; operational EM1 publication and physical serial transport remain
disabled.
