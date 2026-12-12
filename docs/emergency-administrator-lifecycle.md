# EM-FIX-05.1.5 administrator termination

The termination routes operate on existing EM1 records. EM-FIX-05.1.5.1 adds
scheduling, correction preparation, eligibility, and evidence-backed reconciliation.
Neither publication nor radio transport is exposed. No schema change is required.

## API contract

Base: `/api/admin/em1`. Existing active administrator JWT/session validation
applies to every route. Device credentials alone cannot authorize these actions.

| Method | Suffix | Purpose |
| --- | --- | --- |
| GET | /broadcasts/{broadcast_id} | Independent delivery, intent, reservation, command and acknowledgment projections |
| POST | /broadcasts/{broadcast_id}/targets/{target_id}/resolve | Record administrator resolution and safely terminate |
| POST | /broadcasts/{broadcast_id}/resolve-all | Accept eligible target intents in one transaction |
| POST | /broadcasts/{broadcast_id}/targets/{target_id}/cancel | Withdraw an incorrect emergency |
| POST | /commands/{command_id}/recover | Grant one additional attempt for an unresolved rejected or UNKNOWN STOP |

POST requires `Idempotency-Key` (nonempty, at most 100 characters) and
`{"reason":"Emergency addressed"}` (nonblank, at most 500 characters).
Bodies are bounded at 1024 bytes. Success is HTTP 200, including asynchronous
acceptance; it does not mean the node has stopped. Validation failures are 400,
missing/invalid JWT is 401, nonadministrator/inactive user is 403, missing or
LEGACY resources are 404, and conflicting intent/key/recovery state is 409.
Oversized bodies are 413.

Termination returns broadcast ID, accepted intent and per-target projections.
Each projection contains `status` (PENDING, FINALIZED, or bulk CONFLICT),
independent reservation/intent/evidence/final outcome/delivery fields, command
states and acknowledgment identity/timestamps/reason. An individual opposite
intent conflicts. Bulk Resolve All skips conflicting Cancel intents and retains
already finalized targets, including their original outcome. The bulk transaction
commits all eligible intents and its per-target result summary together.

Idempotency is scoped by operation, administrator and key. Identical requests
return the originally committed result snapshot; GET returns current state.
Changed requests under the same key conflict. Repeating the same intent under
a new key preserves the first administrator acknowledgment, time and reason.
Cancel records intent and an audited operation, without fabricating an ADMIN
resolution acknowledgment or a Device ACK.

## Transactions and evidence

Lock all broadcast recipient devices in ascending device ID order before
broadcast, targets and commands in ascending primary key order. Individual
actions use the same ordering as bulk actions. Persist intent, ADMIN resolution
acknowledgment where applicable, unique STOP or reservation release, operation
summary and audit atomically. Existing gateway device locks serialize concurrent
authorization, physical reports and ACK handling with administrator actions.

With no ALERT permit or attempt, NEVER_PERMITTED release fences a queued/leased
ALERT and finalizes RESOLVED or CANCELLED. Otherwise create/reuse the unique STOP,
suppress further ALERT authorization and retain the reservation. Existing
authenticated STOP ACK processing releases the target. Physical evidence that
wins the device lock first may finalize the target; if administrator intent
wins first, physical evidence is retained and verified STOP ACK is still required.
No operation infers termination from timeout, delivery status or administrator intent.

## Recovery

REJECTED STOP -> RETRY_READY and UNKNOWN STOP -> RETRY_READY require a persisted
COMMAND_RECOVERY operation and audit. The recovery reason and administrator are
recorded; rejection attempts remain immutable history. A recovery grants exactly
one more authorized attempt, with an absolute attempt limit equal to the current
attempt count plus one. It does not reset counts or automatically create an
attempt: the existing claim/challenge/authorize workflow creates that attempt
using a fresh unique nonce. Concurrent different requests conflict once the
first recovery is accepted; an identical request returns its original result.
A second rejection is REJECTED; timeout at the granted limit is UNKNOWN.
Another attempt then requires another administrator recovery.
The logical STOP ID and reservation persist throughout.

## Verification and deferred work

Tests cover individual/bulk outcomes, idempotency and conflicts, admin validation,
one-attempt recovery, authenticated STOP release, and absent-Content-Length
gateway limits. Disposable PostgreSQL races cover ACK versus timeout, intent
versus authorization, intent versus physical termination, and concurrent recovery.

## EM-FIX-05.1.5.1 operational contract

The previous routes remain available. Additional routes share the same administrator
authentication, error codes, 1024-byte body limit and Idempotency-Key header on writes.
The table gives paths relative to /api/admin/em1.

| Method and path | Required JSON fields | Result |
| --- | --- | --- |
| GET /rooms/{room_id}/eligibility | None | Advisory eligible flag, device ID, conflict reasons and live_publication_enabled=false |
| POST /broadcasts/{broadcast_id}/hold | reason, expected_version | HELD and new version |
| POST /broadcasts/{broadcast_id}/resume | reason, expected_version | ACTIVE and new version |
| POST /broadcasts/{broadcast_id}/prepare-correction | reason, expected_version | Per-target withdrawal snapshot and correction_ready |
| GET /legacy-blockers | None | Open items by target, broadcast, device or room scope and historical delivery |
| POST /legacy-targets/{target_id}/reconcile | reason, evidence_kind, evidence_reference | Persisted clearance with attribution, actor and UTC time |

GET /broadcasts/{broadcast_id} supplies the schedule version, immutable message,
original and successor links, correction readiness, available actions and conflict
reasons. Targets include room and device, delivery, reservation, intent, evidence,
outcome, acknowledgments and attempt projections. Fetch again after events or a 409.
The version protects schedule and administrator intent changes. Gateway evidence
can change separately and is rechecked under locks. Use the original key only for
a retry of the identical operation. A replay returns the original snapshot.

The database operation scope constraint has no HOLD, RESUME or reconciliation
values. Those writes use the existing unique activity_log.source_key with a
digest of action, actor and key. The audit stores the canonical request fingerprint,
reason and result atomically. The log uniqueness constraint serializes identical
requests. Preserve these audit rows for the lifetime of the replay guarantee.
Correction preparation reuses CANCEL_BROADCAST and replacement uses PUBLISH.

### Scheduling

Send `{"reason":"Check recipient list","expected_version":1}` to Hold. Hold fences
unpermitted ALERT leases and prevents reissuing an old permit. An issued permit
may already have reached the node. No exposure evidence or reservation is removed.
Timeout or TX error with remaining budget may leave an ALERT RETRY_READY during
Hold. It remains unavailable until Resume. STOP can be claimed, retried and
recovered throughout. Resume requires HELD, the current version, no pending
termination intent, unchanged eligible pinned devices, valid provisioning,
no conflicting exposures and at least one unexpired retry-eligible ALERT.
The original five-minute deadline continues during Hold. An expired ALERT cannot
receive another permit. Neither scheduling operation confirms termination.

### Desktop correction sequence

1. Keep the replacement message and selected rooms in desktop session memory.
   Fetch the original projection and submit only reason and expected_version to
   prepare-correction with a new key. The operation covers the full original
   broadcast. It cancels uncommitted targets, preserves existing Resolve/Cancel
   intents and final outcomes, and requests one STOP per potentially exposed
   target when needed. Existing opposing intents are reported as conflicts.
2. Wait for GET to return correction_ready=true. A successful POST alone is
   insufficient. All original targets must be safely released, even when the
   new selection changes. A rejected or uncertain STOP may need operator recovery.
3. Recheck each selected room. The backend-only call is
   `publish_em1(message_text=..., target_room_ids=..., actor_id=..., idempotency_key=..., key_provider=..., supersedes_broadcast_id=original_id)`.
   Use a new publication key and a 1–60 UTF-8 byte message. This call validates
   all new recipients under lock, checks preparation and release, and serializes
   direct successors on the original broadcast. A matching retry returns the
   original result. A second direct successor conflicts. Correct the newest
   broadcast for later changes. No HTTP publication route is enabled.

### Cross-protocol guard and evidence

Both LEGACY create aliases and internal EM1 publication lock devices and then
rooms in ascending order. New LEGACY targets pin an assigned device and create
an OPEN blocker in the same transaction. Unassigned targets remain room-scoped.
Unresolved EM1 reservations, applicable open blockers and LEGACY targets missing
their blocker all prevent overlap. A missing blocker appears with blocker_id=null.
Clearing it creates the evidence row in the clearance transaction. No delivery
status alone releases exposure. Cleared targets are excluded from legacy work
and mutations even if their historical status is PENDING.

Reconcile using the original target ID, for example
`{"reason":"Checked archived dispatch ledger","evidence_kind":"NEVER_SENT","evidence_reference":"ledger-123"}`.
Supported kinds are NEVER_SENT, STOP_ACK and LOCAL_REPORT. Reference length
is 1–120 characters. The client cannot assign a device. The configured trusted
EM1_LEGACY_EVIDENCE_VERIFIER must confirm the reference for the exact kind,
target_id, broadcast_id, room_id and original device_id (possibly null).
It must cover the whole historical exposure, including outstanding gateway
work. The backend rejects NEVER_SENT when dispatch or acknowledgment is recorded.
Without a verifier or a positive match, return 409 and leave the exposure open.
Only isolated fixtures supply a verifier in this phase.

### Realtime refresh

Authenticated administrator sockets receive emergency.lifecycle_updated in the
existing version-1 envelope. Data contains only broadcast_id, change and target_ids.
Refresh the affected broadcast, blockers or eligibility via REST. Hints cover
publication, scheduling, correction, claims, permits, reports, timeout processing,
administrator intent, recovery, verified ACKs, physical reports and reconciliation.
The compatible emergency.broadcast_updated projection continues on delivery
changes. Emit after commit only. Rollbacks and idempotent replays emit nothing.
Delivery is best effort. Refresh on reconnect because missed events are not replayed.

Bridge, Node Simulator, desktop, deployment, operational keys, live publication
and physical actuation remain deferred. Gateway routes still require both TESTING
and EM1_SIMULATION_API_ENABLED.

