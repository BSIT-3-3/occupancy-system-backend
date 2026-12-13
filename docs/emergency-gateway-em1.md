# EM-FIX-05.1.4 simulator gateway contract

Current policy update: `POST /emergency-node-events` returns HTTP 410 after
device authentication. The Room Node button is assistance-only; the Bridge
drops obsolete LOCAL_TERMINATED reports. Resolve and Cancel require an
administrator action, and a permitted alert still requires verified STOP ACK
before the reservation is released. The historical contract below describes
the earlier prototype and is not an enabled termination path.

These device-scoped routes are registered but return 404 unless both Flask
`TESTING` and `EM1_SIMULATION_API_ENABLED` are true. They do not publish EM1,
connect to the Gateway Bridge, or transmit radio frames. Every enabled route
uses the existing per-device `X-Device-Key`; an administrator JWT is not a
substitute. JSON request bodies are capped at 1024 bytes and available-command
results at five entries. Keys are injected as `EM1_RADIO_KEY_PROVIDER`; the
separate, stable 32-byte-or-longer `EM1_CLAIM_DERIVATION_KEY` is also injected.
Neither key is stored in the database or returned by an API.

## Routes

All paths below start with `/api/gateway/devices/{device_id}`.

| Method and suffix | Request | Success result |
| --- | --- | --- |
| GET `/emergency-commands/available?limit=5` | No body; limit 1–5. | `{ "items": [{ "command_id": 42, "kind": "ALERT", "target_id": 9, "claim_generation": 0, "expires_at": "..." }] }` |
| POST `/emergency-commands/{command_id}/claim` | `{ "bridge_id": "bridge-one", "request_id": "random-request-id", "expected_generation": 0 }` | Command ID and kind, opaque `claim_token`, generation, lease deadline, authenticated `challenge_request_frame_b64`. |
| POST `/emergency-commands/{command_id}/authorize-send` | `{ "claim_token": "...", "claim_generation": 1, "challenge_frame_b64": "..." }` | Attempt ID, generation, permit deadline, authenticated `command_frame_b64`, `duplicate`. |
| POST `/emergency-commands/{command_id}/transmissions` | `{ "attempt_id": 3, "claim_generation": 1, "frame_sha256": "64 lowercase hex", "envelope": "TX_DONE\|000000000000002a" }` | `status` (`SENT`/`ERROR`), `duplicate`, `conflict`. `TX_ERROR` uses the approved bounded code. |
| POST `/emergency-command-acks` | `{ "frame_b64": "authenticated ACK" }` | Command ID, result, duplicate/historical/conflict flags. |
| POST `/emergency-node-events` | `{ "frame_b64": "authenticated LOCAL_TERMINATED" }` | ALERT ID, duplicate/resolution-pending flags, authenticated `report_receipt_frame_b64`. |

Invalid fields or frames return 400; missing or wrong HTTP or radio credentials
return 401; cross-device command access returns 404; stale, replayed, or
conflicting evidence returns 409; an oversized body returns 413. Authentication
and authorization are separate checks. Base64 frames are canonical and bounded.

## Claim and challenge lifecycle

Available-command polling reconciles due timeouts transactionally, then lists
eligible commands without claiming or permitting them. STOP sorts before ALERT.
Claims lock the device first and then broadcast, target, command, and attempt.
Only one unexpired active claim is permitted per device. STOP can fence an
unpermitted ALERT claim; it cannot erase a prior permit. Claim generations are
monotonic. The gateway supplies a stable request ID and observed generation;
the backend derives an opaque bearer token using a separate claim secret,
device ID, command ID, generation, and request ID. Only its SHA-256 hash is
persisted. A matching live retry returns the same token and deadline without
extension. An old observed generation is rejected after lease recovery.

The CHALLENGE_REQ header token is the first eight bytes of
`SHA256(b"EM1-CHALLENGE\x00" || ASCII claim_token)`; the frame is signed with
the node's current radio key. The authenticated CHALLENGE must echo that token
in its payload and place the node-issued eight-byte nonce in its header. The
challenge is valid only while the claim lease is live. Authorization inserts
one attempt for that claim generation and node nonce before returning the
signed ALERT or STOP. `(device_id, freshness_token)` prevents reuse across
attempts. A duplicate challenge returns the same frame only while its original
permit remains live and the command remains eligible and unacknowledged; it never extends the
permit. Hold, termination intent, or expiry blocks a duplicate frame response.
After the permit expires, the same claim cannot authorize a new frame.

Simulation defaults are a 30-second claim lease, 2-second send permit, 4-second
ACK timeout, and three automatic attempts. They are configurable as
`EM1_LEASE_SECONDS`, `EM1_PERMIT_SECONDS`, `EM1_ACK_SECONDS`, and
`EM1_MAX_ATTEMPTS`; they are not validated hardware settings. The permit ends
no later than its lease or the ALERT expiry, whichever comes first. ALERT's five-minute publication expiry is independent
of these durations. STOP has no automatic expiry.

## Evidence and recovery

TX_DONE is a gateway transmission report, not proof of reception. TX_ERROR,
timeouts, and missing TX_DONE preserve the authorized attempt as possible
exposure. The next claim uses the same logical command ID with a new generation
and node nonce. Exhaustion becomes UNKNOWN and retains the device reservation.
An unpermitted ALERT claim that expires during Hold becomes RETRY_READY and
remains unavailable until scheduling resumes.
The polling path performs timeout reconciliation under the device/command locks
instead of starting a background worker. A late authenticated ACK can match a
historical attempt without a live lease. The first verified timestamp and
result are retained; contradictory authenticated evidence is audited and
reported as conflict. A late ALERT ACK after STOP release is stored on its
historical attempt without reopening the old target or changing a newer one.

LOCAL_TERMINATED must identify the original ALERT, pinned device, authorized
attempt history, and unique `(device, boot epoch, event sequence)`. It is
persisted before its signed REPORT_RECEIPT is returned. A matching replay
receives the same receipt. Physical evidence releases a target only if there is
no administrator termination intent or STOP pending. Otherwise the evidence
is retained until verified STOP ACK releases the reservation. Existing legacy
gateway routes remain restricted to LEGACY broadcasts.

## Remaining work

Administrator Resolve/Resolve All/Cancel and STOP recovery are implemented in
EM-FIX-05.1.5. Scheduling, correction and reconciliation are documented in
emergency-administrator-lifecycle.md. Live Gateway Bridge and
Node Simulator integration, firmware compatibility, physical radio validation,
operational key provisioning, and deployment configuration remain outside this
phase. The simulator gate is deliberately unavailable in operational Flask
configuration.
