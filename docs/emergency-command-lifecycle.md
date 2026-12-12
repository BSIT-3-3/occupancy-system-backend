# EM-FIX-05.1.3 internal command lifecycle

This phase adds internal services only. No route invokes `publish_em1`; no
gateway, radio, simulator, or desktop path transmits EM1.

## Publication transaction

`publication.py` validates 1–60 UTF-8 bytes, visible text, administrator
identity, selected room IDs, and the idempotency key. It canonicalizes the
message and sorted room IDs into a SHA-256 request fingerprint. A matching
persisted PUBLISH operation returns its original broadcast; a changed request
with the same actor/key conflicts.

The service locks selected `room_device` rows in ascending device ID order,
rechecks the persisted idempotency result, then locks selected rooms before
writing. This ordering lets a concurrent identical retry return the first
result after its device lock is released. All rooms must be active and have one
registered pinned device. Each device needs a radio address, active key-version
metadata, and a 32-byte key from the injected external provider. Existing
unresolved reservations and OPEN legacy blockers scoped to the device or its
current room reject the whole request. Offline status alone does not reject an
emergency; queuing for an offline node remains possible.

In one transaction it inserts the EM1 broadcast, unresolved target reservations,
one ALERT per target, one PUBLISH operation, and one audit record. ALERT expiry
is five minutes from `published_at`. The database partial unique reservation
index and command unique indexes backstop service validation. A uniqueness
race becomes a domain conflict, except that an identical idempotency request
returns the committed result. No external event is published in this phase.

Existing device reassignment and device/room deactivation services now take
the device lock and reject changes while that device has an unresolved EM1
reservation. Ordinary device metadata edits remain permitted.

## Command creation

`commands.py` creates an ALERT only for a new unresolved EM1 target. It stages
the UTF-8 bytes and pinned device ID once. `ensure_stop_command` requires an
unresolved EM1 target, RESOLVE or CANCEL intent, prior send-permit evidence,
and an active administrator. It locks device, broadcast, target, then command;
it returns the existing STOP or creates one referencing the original ALERT.
STOP has no expiry. Neither command builder commits on its own.

## Transmission state graph

`transitions.py` is an internal validator and mutator; it does not authenticate
external reports. An ACK transition requires a matching persisted attempt with
acknowledgment evidence set by a later dedicated verification service.

| From | Allowed next states | Preconditions beyond graph membership |
| --- | --- | --- |
| QUEUED | LEASED, CANCELLED, EXPIRED | Claim requires eligible unresolved target, current generation, token hash, owner, and future lease deadline; cancel requires no permit; expiry requires elapsed ALERT expiry. |
| LEASED | PERMITTED, RETRY_READY, UNKNOWN, CANCELLED, EXPIRED | Permit needs current claim, persisted attempt, and live permit deadline; retry or UNKNOWN needs expired lease; cancel needs no permit. |
| PERMITTED | SENT_UNCONFIRMED, RETRY_READY, UNKNOWN, ACK_ACTIVATED, ACK_STOPPED, REJECTED, EXPIRED | Send report needs persisted SENT evidence and command timestamp; retry/unknown needs timeout or error; verified ACK result must match command kind. |
| SENT_UNCONFIRMED | RETRY_READY, UNKNOWN, ACK_ACTIVATED, ACK_STOPPED, REJECTED, EXPIRED | Timeout or error governs retry/unknown; verified ACK can arrive late. |
| RETRY_READY | LEASED, CANCELLED, EXPIRED, ACK_ACTIVATED, ACK_STOPPED, REJECTED | Reclaim obeys expiry, schedule, intent, and attempt budget; cancel only without permit. |
| UNKNOWN | RETRY_READY, ACK_ACTIVATED, ACK_STOPPED, REJECTED, EXPIRED | Retry requires a persisted COMMAND_RECOVERY operation and audit; late verified ACK remains possible. |
| EXPIRED | ACK_ACTIVATED, REJECTED | Only a formerly permitted ALERT can have a matching late verified ACK. |
| REJECTED | RETRY_READY | EM-FIX-05.1.5 permits audited administrator recovery for STOP only, granting one additional attempt. |
| ACK_ACTIVATED, ACK_STOPPED, CANCELLED | None | Terminal command states; target reservation remains separate. |

`EXPIRED` applies only to ALERT after its deadline. `CANCELLED` requires proof
there was no send permit or attempt. Transitioning out of a lease or into a
terminal no-send state clears lease credentials and advances claim generation.
Permits, attempts, timestamps, and hashes remain historical evidence. The
simulation default is three attempts; each audited recovery operation permits
one extra attempt on the same command ID. These are not hardware-validated
timings or retry settings. A timeout or missing report never proves no send.

## Reservation release

`reservations.py` locks device, broadcast, target, and command before release.
It accepts only persisted evidence:

* `NEVER_PERMITTED`: administrator RESOLVE/CANCEL intent; no ALERT permit or
  attempts and no STOP. It cancels or retains an already expired ALERT, fencing
  claims before releasing the reservation.
* `STOP_ACK`: administrator RESOLVE/CANCEL intent and the unique STOP in
  ACK_STOPPED with a persisted verified STOPPED attempt.
* `PHYSICAL_REPORT`: a matching authenticated physical event record and prior
  permit, with no administrator STOP pending. Physical termination sets RESOLVE
  intent for the schema's final-outcome constraint.

Release stores evidence, outcome, timestamp, and audit. Repeating the same
release is idempotent. A different later release conflicts. A command cannot
transition to an activation state after its target has been released.

## Compatibility and remaining boundary

Legacy create still produces LEGACY rows. Legacy pending, dispatch, failure,
and acknowledgment services now filter `protocol_mode = LEGACY` so they cannot
mutate EM1 targets. Historical delivery status is never treated as verified
termination, and OPEN reconciliation blockers are not cleared here.

Claim/lease orchestration and authenticated gateway evidence are implemented in
EM-FIX-05.1.4. Resolve, Resolve All, individual Cancel and STOP recovery are
implemented in EM-FIX-05.1.5; see emergency-administrator-lifecycle.md.
Hold/Resume/Correction, reconciliation administration and realtime integration
remain later work.
The service assumes external key-provider availability but does not provision
or store secrets. Direct privileged SQL can bypass service-level immutability;
the application does not expose an EM1 mutation route.
