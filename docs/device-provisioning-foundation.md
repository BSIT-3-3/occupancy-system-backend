# DEV-PROV-02 — Device provisioning backend foundation

This phase adds a migration and service layer. It registers no provisioning
HTTP endpoints, changes no WinForms controls, and does not enable physical
radio or operational EM1 publication. The migration is **not** applied to the
development `dbrooms` database in this phase.

## Persistence and compatibility

`device_provisioning_profile` records SIMULATED or PHYSICAL kind separately
from `room_device`, so the ordinary server can still query an unmigrated
development database. Existing `registration_status` values are untouched.
`device_http_credential` holds only versioned SHA-256 hashes. Raw HTTP
credentials and 32-byte radio keys live in an injected external secret store.
`device_enrollment` records the administrator, request fingerprint, stable
secret reference, versions, stage, and audit reference. Challenges store only
nonce hashes and bounded attempt/expiry metadata. PostgreSQL partial unique
indexes enforce one active HTTP version, one active radio version, one open
enrollment, and one open challenge per purpose. The existing unique radio
address constraint remains authoritative.
New simulated enrollments are capped at five distinct devices until Bridge
and radio capacity are verified. The current CLI and manifest remain separate
from this service until dynamic discovery is implemented.

The existing `DEVICE_API_KEY_HASHES` environment map remains the default
authentication path. `DEVICE_DYNAMIC_CREDENTIALS_ENABLED` is **off** by
default. After the migration and future Bridge integration, enabling it makes
registered devices with credential rows authenticate only against the active
database hash; devices without rows retain the old environment-map fallback.
No per-device credential is placed in `RoomDevice.to_dict()`.

## Service contracts (internal, not routes)

All administrator methods require a real active ADMIN actor ID. Mutations
commit their own transaction and audit through `activity_log`.

| Method | Contract and result |
| --- | --- |
| `read_provisioning_status(device_id, actor_id=...)` | Non-secret registration, profile, active version and latest enrollment projection. |
| `start_enrollment(device_id, actor_id=..., idempotency_key=..., device_kind=..., action='ENROLL' or 'ROTATE', secret_store=...)` | Device-first lock; legacy/unresolved exposure guard; address allocation independent of room number; durable REQUESTED operation; external get-or-create; STAGED versions. Same actor/key/fingerprint replays the operation. |
| `resume_enrollment(enrollment_id, actor_id=..., secret_store=...)` | Completes a REQUESTED operation with the original external secret reference after interruption; requires an active administrator. |
| `issue_configuration(enrollment_id, actor_id=..., reference=...)` | Records that configuration was issued to a trusted simulator channel. This is not proof of installation. |
| `create_challenge(enrollment_id, actor_id=..., purpose='HTTP' or 'RADIO')` | Creates a 32-byte nonce with a 60-second expiry; invalidates the prior open challenge for that purpose. Returns the nonce once to a trusted adapter. |
| `verify_proof(device_id, enrollment_id, challenge_id, nonce_hex=..., proof_hex=..., verifier_id=..., secret_store=...)` | Checks a domain-separated HMAC for the matching device and operation. A challenge is single-use, expires, and permits at most three invalid proofs. Both HTTP and RADIO proofs move the enrollment to VERIFIED. |
| `activate_enrollment(enrollment_id, actor_id=..., secret_store=...)` | SIMULATED only. Rechecks blockers, secrets and staged versions; retires old versions, activates new versions and registers the device in one transaction. Physical activation is disabled. |
| `revoke_credentials(device_id, actor_id=..., reason=...)` | Blocks unresolved EM1 targets, revokes active HTTP metadata, retires radio metadata, deactivates reporting, and audits. Raw historical radio keys are retained for late authenticated evidence. |

The HMAC proof domain includes the purpose, device ID, enrollment ID, and
nonce. Neither an administrator status update nor a proof for a different
device can set VERIFIED. This simulator-compatible proof is a backend
foundation; a physical provisioning transport and firmware support remain
unverified and disabled.

## External consistency and restart

REQUESTED is committed before writing external secrets. The secret store's
`get_or_create(secret_ref)` must be atomic and return the same material on
retry. If that store fails, REQUESTED remains. If the second database
transaction fails, the store retains its staged bundle and replay resumes
with the same bytes. A partial or corrupted bundle fails closed and requires
operator recovery; it is never silently replaced. The provided directory
adapter is for local development only and uses exclusive creation and private
file permissions. Windows inherited ACLs still require deployment review.

`EnrollmentRadioKeyProvider` implements the existing EM1 key lookup contract
for activated enrollment versions. It retains old radio material for late
ACK validation while the current metadata version governs new sends. No
Bridge component receives raw radio keys in this phase.

## Future integration gates

The Device Management API and desktop must change new registrations to
PENDING together. Existing REGISTERED devices keep occupancy, assistance,
and heartbeat behavior. Future API routes must authenticate the simulator
adapter before accepting proof, turn on dynamic HTTP credential lookup only
after migration, prevent ordinary status updates from activating enrolled
devices, and configure the external secret provider. Dynamic Bridge discovery
and per-node simulator persistence are separate phases. LEGACY blockers and
unresolved EM1 reservations remain publication blockers.
