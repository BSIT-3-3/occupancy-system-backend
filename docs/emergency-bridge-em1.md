# EM-FIX-05.2.1 Gateway Bridge handoff

Current policy update: the Bridge no longer forwards LOCAL_TERMINATED frames.
The Room Node button controls assistance only; administrator Resolve or Cancel
creates STOP and the node automatically returns an authenticated STOP ACK.
Historical physical-button scenarios below are superseded.

## What runs now

`api/gateway/bridge.py` still starts the physical serial adapter **only for
legacy `RX|STATUS`**. It reads the configured serial port and processes status
through the existing heartbeat, occupancy and assistance functions. Those HTTP
calls now run in a separate status worker, so they do not pause serial reads.
The serial startup reconnects after a read/open failure. It does not enable
EM1, invoke internal EM1 publication or transmit physical EM1 frames.

`EmergencyBridge` in `api/gateway/em1_bridge.py` accepts an injected duplex
transport and API adapter for simulator testing. `SerialDuplexTransport` is
explicitly rejected when EM1 is enabled. The Bridge holds no radio keys and
never signs a radio frame. The backend supplies authenticated CHALLENGE_REQ,
ALERT, STOP and REPORT_RECEIPT bytes; the Bridge forwards those bytes without
changing the frame. It performs structural parsing and routing only. Radio
authentication and state transitions remain backend/node responsibilities.

## Worker and queue model

One reader thread classifies bounded lines. A status worker handles legacy
`RX|STATUS`; a response worker forwards EM1 node responses and TX reports;
one writer thread serializes all outbound frames. There is one polling thread
per provisioned device, at most five. Polling also has a per-device nonblocking
lock, so an external call cannot overlap its device's poll. Status, response and
writer queues are bounded at 32, 64 and 16 entries respectively. Queue
overflow is dropped rather than expanding memory; unresolved backend commands
remain reserved for reconciliation. A bounded 128-entry map correlates TX
reports to known attempts. No raw frame, HTTP device credential, claim token or
radio key is logged.

`start()` is idempotent for a running instance. `stop()` signals workers,
closes the transport, joins workers, and discards in-memory claims and report
correlation. A stopped instance cannot be restarted; a reconnect creates a new
instance. A new instance polls the backend and uses its current claim
generation. It never restores a stale in-memory claim or cached command frame.
Serial writes are queued with STOP ahead of ALERT. The writer checks the
backend permit deadline immediately before writing and drops expired frames.
A successful write is not evidence of radio delivery.

## Simulator-only configuration

The production entry point keeps `em1_enabled=False`. EM1 testing requires
constructing an `EmergencyBridge` with an **injected fake duplex transport**, a
`GatewayHttpClient` pointed at an isolated test backend, and an explicit list
of at most five `BridgeDevice(device_id, device_key, radio_address)` records.
Device IDs and radio addresses must be unique. Each HTTP request uses the
corresponding device's `X-Device-Key`; the Bridge does not use a shared Gateway
credential. Backend testing must enable `TESTING` and
`EM1_SIMULATION_API_ENABLED`, supply dummy node radio keys through the backend
key provider and a separate claim derivation key, and provision the test
devices in its disposable database. Keep these values out of source control
and logs. Existing historical LEGACY blockers remain untouched; use newly
isolated rooms and devices.

`poll_seconds=2` with `poll_jitter=0.1` is the simulator default: the interval
is randomized within ten percent. Valid configured intervals are 0.1–60
seconds and jitter 0–50 percent. The backend's 30-second lease, two-second
permit, four-second ACK timeout, three-attempt budget and five-minute ALERT
expiry remain authoritative simulation defaults, not hardware settings.
Legacy startup obtains its serial port and backend origin from `SERIAL_PORT`
(or `GATEWAY_SERIAL_PORT`) and `BACKEND_URL` (or `BACKEND_API_URL`); it no longer
falls back to a machine-specific port or server address. Existing
`DEVICE_KEY_101`/`DEVICE_KEY_102` mapping remains for legacy status traffic.

## EM1 exchange

For each device, the Bridge polls
`GET /api/gateway/devices/{device_id}/emergency-commands/available?limit=5`,
selects STOP first, then POSTs
`/emergency-commands/{command_id}/claim` with bridge ID, unique request ID and
the observed generation. It sends the returned authenticated CHALLENGE_REQ as
`TX|EM1|<canonical Base64>`. An `RX|EM1|<CHALLENGE>` is forwarded unchanged to
`/emergency-commands/{command_id}/authorize-send` with the current claim token
and generation. A stale or displaced claim is ignored. A successful response
is queued as `TX|EM1|<authenticated ALERT or STOP>`, subject to its permit
deadline. The Bridge never reuses an expired cached frame.

`TX_DONE|<16 lowercase hex command ID>` and
`TX_ERROR|<16 lowercase hex command ID>|<bounded code>` are posted to
`/emergency-commands/{command_id}/transmissions` with the authorized attempt
ID, generation and SHA-256 of the exact signed frame. `RX|EM1|<ACK>` is sent to
`/emergency-command-acks`, even when it arrives before a TX report or after a
timeout. `RX|EM1|<LOCAL_TERMINATED>` is sent to
`/emergency-node-events`; a matching signed REPORT_RECEIPT from the backend is
queued as `TX|EM1|<Base64>`. Duplicates are forwarded to the backend for its
idempotent evidence handling. Network errors, HTTP 429 and server failures
retry in the bounded response queue. Permanent authentication and conflict
responses are left to the backend's authority and are not retried locally.

The approved TX report envelope carries only the logical command ID. After a
second claim generation, a delayed report from an earlier attempt cannot be
distinguished from the new attempt's report. The Bridge therefore **does not
attribute TX_DONE or TX_ERROR after generation one**. The backend retains
possible exposure and relies on authenticated node ACK or timeout/recovery.
EM-FIX-05.2.2 must test this conservative behavior; any attempt-level serial
correlation change needs a separate protocol review. A Bridge process restart
also loses its bounded in-memory response queue. The simulator must retry
LOCAL_TERMINATED until a signed receipt and should exercise lost ACK behavior;
the backend must never infer no transmission from missing Bridge reports.

## EM-FIX-05.2.2 Node Simulator handoff

Implement an injected fake duplex peer, not physical radio or firmware. It
must use the EM1 frame and serial codecs, distinct dummy node keys and radio
addresses, and persistent per-node command deduplication, one-alert state,
STOP tombstones, and local termination event identity across restart. It must
verify backend-signed frames and signed REPORT_RECEIPT; the Bridge does not
verify HMAC. Fault tests should delay/drop/duplicate CHALLENGE, TX reports,
ACK and LOCAL_TERMINATED; reorder ACK and TX report; expire claims and permits;
restart either process; reject STOP; and confirm backend reservation and audit
outcomes. The test harness must construct the Bridge explicitly with the fake
transport and provisioned dummy devices. Live publication, desktop controls,
physical radio and production key provisioning remain separate work.

## Verification record

Nine fake-duplex Bridge tests verify polling, claim/challenge coordination,
signed frame forwarding, STOP priority including a full queue, one writer,
expired permits, stale and invalid challenges, temporary backend outage,
TX_DONE/TX_ERROR, ACK and physical report forwarding, duplicate receipts,
restart and cleanup, and legacy status dispatch. The focused Bridge, upstream
gateway, EM1 gateway and codec run passed **47 tests**. The complete ordinary
backend suite passed **285 tests with 24 skipped**. Those skips are the
PostgreSQL-only cases requiring an explicitly isolated test database; the
previous backend verification ran all 24 separately. Focused Ruff, Python
compilation and `git diff --check` passed. Repository-wide Ruff still reports
56 preexisting findings outside this phase's changed Bridge files.
