# EM-FIX-05.1.6 backend integration verification and EM-FIX-05.2 handoff

## Scope and result

The implemented database foundation, EM1 codec, internal publication, command
state machine, simulator-gated gateway routes, administrator lifecycle services,
legacy guard, and realtime hints were reviewed together. No application
integration defect requiring a production-code or schema change was confirmed.
New PostgreSQL workflow tests and an opt-in PostgreSQL device reconciliation
test configuration close verification gaps. The existing database remains at
`e5f1a1b2c3d4` with its 15 OPEN legacy blockers unchanged.

The backend is ready for **isolated Gateway Bridge and Node Simulator integration
testing**, subject to the gates below. It is not ready for live EM1 publication
or physical radio deployment. No HTTP publication route invokes the internal
`publish_em1` service. Gateway EM1 routes require `TESTING` and
`EM1_SIMULATION_API_ENABLED`; no backend component sends an EM1 frame to a radio.

## Integrated lifecycle and trust boundaries

| Area | Integration verified | Remaining boundary |
| --- | --- | --- |
| Migration and models | Fresh migrations, partial unique unresolved reservation, unique ALERT/STOP and attempt/ack constraints; model drift check | Historical blockers require trusted reconciliation evidence |
| Protocol | Versioned big-endian EM1 frames, strict UTF-8 limit, HMAC-SHA-256 tags, bounded serial envelopes and golden vectors | Firmware/physical radio compatibility unverified |
| Publication | Internal administrator validation, device-first locks, active key metadata and injected key lookup, one unresolved device reservation, audit/idempotency | No live publication endpoint or transport |
| Gateway | Device HTTP key, scoped command lookup, claim generation/lease, authenticated challenge, single-use node nonce, bounded permit, TX report, ACK and physical report | Bridge and node processes not connected |
| Operations | Resolve, Resolve All, Cancel, Hold, Resume, Correction preparation and linked replacement, STOP recovery | Desktop controls and operational key provisioning deferred |
| Legacy | LEGACY/EM1 overlap guard, pinned new LEGACY targets, room-scoped historical exposure, fail-closed evidence verifier | No production verifier; 15 existing OPEN blockers |
| Realtime | Version-1 administrator-only lifecycle hints after commit, compatible delivery event, REST projection as source of truth | Best-effort delivery; reconnect must refresh |

Commands retain immutable IDs and attempt evidence. An administrator intent
fences further ALERT authorization. A target releases only for conclusively
NEVER_PERMITTED ALERT, authenticated STOPPED ACK, or authenticated physical
termination without an outstanding administrator STOP. A timeout, missing TX
report, radio error, or lost ACK leaves possible exposure and keeps the device
reserved. A first late ACK can update its historical attempt, but cannot undo
a released target or affect a replacement emergency. Conflicting later evidence
is audited without reversing a terminal outcome.

The full-broadcast correction rule is intentionally stricter than the
per-device reservation invariant: **every original target must be safely
released before any linked replacement is published**. Original message,
recipients, command IDs, attempts and audit history remain immutable. One
direct successor is permitted. A later correction must link to the newest
broadcast. The verification phase did not redesign this policy.

## Verification coverage

The isolated PostgreSQL workflow tests cover ALERT claim, authenticated
challenge, permit, TX report and ACTIVATED ACK; administrator Resolve followed
by a verified STOP and reservation release; subsequent publication for the
same device; LOCAL_TERMINATED with signed REPORT_RECEIPT and duplicate handling;
Hold through ALERT expiry and NEVER_PERMITTED cancellation; full-broadcast
correction; and an initial late ALERT ACK after STOP release. Existing emergency
tests cover mixed Resolve All outcomes, STOP recovery, lost reports/timeouts,
replayed challenges, expired permits, cross-device access, invalid tags,
reassignment, cross-protocol conflicts, legacy fail-closed reconciliation,
rollback/idempotent realtime behavior and administrator authorization.

Disposable PostgreSQL race tests cover concurrent EM1 publication, LEGACY/EM1
publication, competing claims, ACK versus timeout, intent versus ALERT
authorization, intent versus physical termination, Hold versus authorization,
duplicate Hold and concurrent STOP recovery. The previously skipped refresh
authentication races and device heartbeat/reconciliation row-lock race also run
against isolated PostgreSQL. The ordinary suite intentionally skips tests that
require an explicitly isolated PostgreSQL URL; they are run separately there.

The current database was queried read-only for migration revision and blocker
count. PostgreSQL tests use generated disposable databases and generated
schemas, dummy radio keys and dummy HTTP device keys. Tests do not target the
existing 15 historical blockers. The migration/model check runs against a
fresh isolated schema and reports no drift. Existing migration code emits a
Flask-SQLAlchemy `get_engine` deprecation warning; this is not a migration
failure and is outside this integration phase.

Final verification totals: ordinary `pytest -q` completed with **276 passed,
24 skipped**. The skipped cases are 19 emergency PostgreSQL cases (13 existing
and six added here), four refresh-authentication PostgreSQL cases and one
device row-lock race; their fixtures require an explicitly isolated database.
Those same **24 PostgreSQL-specific cases passed** in a separate disposable
database run, with no skips. Python compilation and Ruff checks on the new
test file passed; the changed device test file's new imports passed Ruff's
import-order rule. Repository-wide Ruff remains nonzero with 58 existing
findings in unrelated code and three older findings in the touched device
test file. `git diff --check` passed. No schema or application-code changes
were made in this verification phase.

## Realtime contract for desktop integration

Authenticated active administrator sockets receive
`emergency.lifecycle_updated` inside the existing version-1 envelope. Its data
is limited to `broadcast_id`, `change`, and `target_ids`; it contains no claim
token, device HTTP key, radio key or signed frame. Delivery changes also emit
the compatible `emergency.broadcast_updated` event. Service calls publish only
after successful commit. Rollback and idempotent replay emit no lifecycle hint.
Events are best-effort refresh hints: the desktop must GET the administrator
broadcast projection (or blocker/eligibility projection) after an event, on
reconnect and after a conflict. It must not infer physical alarm state from an
administrator action or a Socket.IO hint.

## EM-FIX-05.2 Gateway Bridge and Node Simulator handoff

### Safe isolated setup

Create a dedicated, disposable PostgreSQL database for the integration run.
Apply migrations to head. Seed new test rooms and registered Room Nodes with
unique device IDs and radio addresses; do not reuse a room/device associated
with an OPEN historical LEGACY blocker. Configure each node's active
`emergency_radio_key_version` metadata and provide its distinct 32-byte dummy
radio key through an injected provider. Configure separate dummy HTTP
`X-Device-Key` credentials and a stable, independent claim derivation key.
Enable `EM1_SIMULATION_API_ENABLED` only with Flask `TESTING`. Keep real serial
ports, physical actuation and live publication disabled. Direct service-level
publication can seed EM1 broadcasts in this isolated test harness; the desktop
must not be pointed at that harness as an operational publication API.

### Bridge sequence and endpoints

All gateway paths are device-scoped under
`/api/gateway/devices/{device_id}` and require that device's `X-Device-Key`.
See [gateway contract](emergency-gateway-em1.md) for exact request/response
fields and errors. The Bridge should:

1. Poll `GET /emergency-commands/available?limit=5` at the configurable
   two-second simulation default. STOP is listed before ALERT.
2. POST `/emergency-commands/{id}/claim` with bridge ID, stable request ID and
   observed generation. Persist the returned token, generation and lease
   deadline for the current operation. Repeated claims with that identity do
   not extend the 30-second simulation lease.
3. Send the authenticated `CHALLENGE_REQ` frame as `TX|EM1|<Base64 frame>`.
   Relay an authenticated node `CHALLENGE` received as `RX|EM1|<Base64 frame>`
   to POST `/emergency-commands/{id}/authorize-send` with the claim token and
   generation. Do not generate the node challenge in the Bridge.
4. Send only the returned signed command frame as `TX|EM1|<Base64 frame>` and
   only before the permit deadline. Report the observed serial `TX_DONE` or
   `TX_ERROR` envelope to POST `/emergency-commands/{id}/transmissions` with
   attempt ID, generation and frame SHA-256. A missing report is uncertainty,
   not proof of no send.
5. Relay authenticated `ACK` frames received as `RX|EM1|<Base64 frame>` to
   POST `/emergency-command-acks`. Relay `LOCAL_TERMINATED` to POST
   `/emergency-node-events` and return the signed `REPORT_RECEIPT` to the node
   as `TX|EM1|<Base64 frame>`. Retry a report until its matching receipt.

HTTP request bodies are capped at 1024 bytes even when Content-Length is
absent. EM1 serial envelopes are at most 160 bytes excluding an optional line
ending. The simulation defaults are a two-second poll, 30-second lease,
two-second send permit, four-second ACK timeout and three automatic attempts;
ALERT expires five minutes after publication, while STOP has no automatic
expiry. These are configurable simulation values, not validated hardware
settings. Reclaim after a lease/timeout uses the observed new generation and
a new node freshness token. STOP recovery requires a separate administrator
action and preserves the logical STOP ID and all previous attempts.

### Node simulator responsibilities and faults

The node must verify EM1 version, address, key ID, tag, command identity and
freshness before action. It must persist enough deduplication and STOP tombstone
state across restart to keep one unresolved alert and reject replayed ALERTs.
It must not depend on a reliable wall clock. It returns authenticated
ACTIVATED, STOPPED or a defined rejection; a physical button event terminates
the corresponding local alert and produces an authenticated LOCAL_TERMINATED
with persistent boot epoch and event sequence. It verifies the matching signed
REPORT_RECEIPT before dropping a pending local report.

Fault injection should include dropped/late/duplicated ACKs, missing or
contradictory TX reports, delayed challenge, lease/permit expiry, reused nonce,
wrong key/address/tag, process restart before/after actuation, STOP before
ALERT, rejected STOP and administrator recovery, simultaneous remote/physical
termination, Hold/Resume while a permit may exist, ALERT expiry and a late
historical ACK after a newer emergency is reserved. Inspect REST projections,
attempt history, audit and reservations after each run.

## Integration gates and known limits

No production legacy evidence verifier is configured, so the existing 15
blockers cannot be cleared by current backend configuration. Isolated,
provisioned devices allow simulator testing without clearing them. Live EM1
publication remains deliberately unavailable pending cross-protocol eligibility
review, desktop/API work and an explicit enablement decision. Gateway Bridge,
Node Simulator, firmware button behavior, physical radio timing, operational
key provisioning and hardware failsafe/restart behavior remain unverified.
