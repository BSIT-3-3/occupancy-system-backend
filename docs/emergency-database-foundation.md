# EM-FIX-05.1.1 database foundation

This revision is schema only. EM1 publication and every operational endpoint remain
disabled until later phases. Existing create and gateway routes continue to write
LEGACY records. No migration may infer physical delivery from old statuses.

## Independent lifecycle dimensions

* `emergency_broadcast.protocol_mode` is `LEGACY` or `EM1`. Existing rows are
  `LEGACY`; only future publication services may create `EM1` rows.
* `schedule_state` is `ACTIVE`, `HELD`, or `CLOSED` for EM1. It controls new
  ALERT permits, not physical alarm state. A session-local draft has no row.
* A target's `reservation_state` is `UNRESOLVED` until evidence-based release.
  Its `administrative_intent` is independently `RESOLVE` or `CANCEL`, or null.
  `termination_evidence` is `STOP_ACK`, `PHYSICAL_REPORT`, or
  `NEVER_PERMITTED`. `final_outcome` is `RESOLVED` or `CANCELLED` only when the
  reservation is released. `delivery_status` remains the legacy-compatible
  ALERT delivery projection, never a reservation or termination signal.
* Command `transmission_state` records queue, claim, permit, transmission,
  retry, uncertainty, and verified result. Historical attempts are append-only.
  A permit is permanent evidence of possible exposure even if the current
  command state later becomes `RETRY_READY` or `UNKNOWN`.

## Transition contract for later services

All selected `room_device` rows are locked in ascending `device_id` order,
followed by broadcast, target, command, and attempt rows in ascending primary
key order. Publication is all-or-nothing. The partial unique target index is
the database backstop against concurrent publications to the same device.
Device reassignment and deactivation must use the same device lock and refuse
changes that would invalidate an unresolved EM1 target. New EM1 targets must
pin the registered device and its room; SQL constraints cannot compare those
two foreign rows, so the service must validate that association.

`QUEUED` and `RETRY_READY` are claimable when scheduling permits. An expired
`LEASED` claim is fenced by a new generation and becomes claimable again.
A radio error or acknowledgment timeout returns a command to `RETRY_READY`
if attempts remain. A permit is still possible-exposure evidence during every
retry. Exhaustion gives `UNKNOWN`; a later audited
operator recovery can create another attempt on the same immutable command ID.
No retry deletes or rewrites an earlier attempt. STOP is one logical command
per ALERT, including during recovery. A late authenticated ACK can resolve
uncertainty but cannot reopen a target released by verified termination.

Resolve and Cancel are distinct intents. Both suppress future ALERT permits.
Cancel with no permit can release as `CANCELLED` and `NEVER_PERMITTED`; Resolve
with no permit can release as `RESOLVED` and `NEVER_PERMITTED`. After any permit,
both require the unique STOP command unless a physical termination report
resolves a target with no administrator STOP pending. A physical report that
arrives while administrator STOP is pending is retained as evidence but does
not replace the required STOP ACK. Bulk Resolve All accepts the intent for
eligible unresolved targets in one database transaction, records an operation
summary for per-target outcomes, and leaves each target independently pending
until its own evidence arrives. An existing conflicting Cancel intent returns
per-target conflict; it is never silently replaced by Resolve. Already final
targets remain untouched.

Published message and recipients are immutable. A correction stops the
original target first and publishes a linked replacement only after release;
the replacement text remains a desktop session-local draft while waiting.
For EM1, the later publication service must validate 1–60 encoded UTF-8 bytes
and set ALERT expiry to five minutes after publication. The command payload
column stores bytes and enforces the 60-byte upper bound. STOP has no expiry.

## Evidence, freshness, and idempotency

`emergency_radio_key_version` stores only `(device_id, key_id)` metadata, not
the raw secret. Attempts and physical reports retain the historical key ID so
late authenticated evidence can be checked with a retained external key. A
later key-retirement service must refuse retirement while any permitted frame
or late ACK can still require that key. An attempt binds command, device,
claim generation, eight-byte node freshness token, key ID, frame digest,
and permit deadline. `(device_id, freshness_token)` is unique. The service
must validate that attempt.device_id matches command.device_id, that the key
version belongs to that device, and that an ACK matches an authorized attempt.

`emergency_operation` persists scope, actor, idempotency key, canonical request
fingerprint, and resulting IDs or summary. Duplicate key and matching
fingerprint returns the existing result; a different fingerprint conflicts.
The existing `activity_log` is the audit trail. One immutable ADMIN and one
immutable PHYSICAL acknowledgment may coexist per target. Physical event
identity `(device_id, boot_epoch, local_event_seq)` is globally unique. The
service must verify the radio frame, target/device match, and prior permit;
no database constraint can verify cryptography or physical actuation.

## Historical exposure

The migration creates one OPEN `emergency_legacy_blocker` per historical
target, preserving original statuses and timestamps. A pinned recipient is
copied as device attribution. If the target has no pinned recipient, the
blocker remains room-scoped with `device_id = NULL`; no device attribution is
invented. Later EM1 publication must reject a device with an OPEN blocker for
that device **or** its current room. Historical PENDING, DISPATCHED,
ACKNOWLEDGED, and FAILED are all ambiguous without verified termination or
proof of no send. Clearing requires evidence kind and reference, administrator,
reason, timestamp, and a matching activity log in one transaction. The
reconciliation service is deferred. Downgrade removes the new evidence schema
and therefore loses any future EM1 and reconciliation data; it must not be
used after EM1 is enabled without a reviewed export/recovery plan.

## PostgreSQL and compatibility

PostgreSQL partial indexes enforce one unresolved EM1 target per device and
one ALERT per target. SQLite gets matching partial indexes for isolated
model tests, but does not reproduce PostgreSQL row locks or concurrency.
New nullable columns and LEGACY defaults keep existing routes functional.
Legacy services must gain `protocol_mode = LEGACY` guards before EM1 can be
enabled; this phase deliberately does not change their API behavior.
