# EM-FIX-05.1.5 administrator termination

The administrator JWT routes below operate only on existing EM1 records.
They do not expose publication or radio transport. The legacy cross-protocol
eligibility guard remains a mandatory blocker before enabling live publication.
No schema or migration changes are needed.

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

Hold, Resume, Correction, legacy blocker administration, desktop/realtime
integration, Bridge/Node Simulator integration, deployment, real key provisioning,
live publication and physical actuation remain deferred. The existing EM1
gateway gate still requires TESTING and EM1_SIMULATION_API_ENABLED.

