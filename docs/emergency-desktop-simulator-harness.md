# EM-FIX-05.3.2: isolated desktop simulator harness

This is a separately launched, loopback-only integration harness for the
future WinForms EM1 client. One Python process starts the migrated Flask
backend, REST and Socket.IO at `http://127.0.0.1:5001`, the existing Gateway
Bridge, a simulated duplex Gateway, and five persistent simulated Room Nodes.
The port is configurable. No second backend, serial device, operational radio
key, or live EM1 publication route is involved. The ordinary backend process
registers the simulator publication route only when explicit paired development
simulation mode is enabled. That mode is separate from this isolated harness.

The earlier `--em1-simulation` console remains a separate, listener-free
mode; see [its manual guide](emergency-simulator-manual-testing.md). This
network mode does not clear the existing 15 legacy reconciliation blockers
in the normal database.

## Windows setup and launch

Use a local PostgreSQL instance. The repository `.env` supplies `DB_HOST`,
`DB_PORT`, `DB_USER`, and `DB_PASSWORD`; `DB_HOST` must be `localhost`,
`127.0.0.1`, or `::1`. In pgAdmin, connect with that same DB role to the
`postgres` maintenance database and create a **new empty database owned by
that role**:

```sql
CREATE DATABASE em1_sim_desktop;
```

Use a different `em1_sim_...` name if that name exists. The harness rejects
the `.env` `DB_NAME`, any nonlocal DB host, an existing database comment, any
existing public relation on first use, or a database owned by another role.
The name prefix alone does not prove isolation. First use pairs the database
with a new empty storage directory through a random ownership nonce in a
PostgreSQL database comment and `desktop-owner.json`. It provisions five
`EM-SIM-1` through `EM-SIM-5` identities, addresses 1–5, dummy HTTP device
keys, and distinct dummy 32-byte radio keys in
`dummy-provisioning.json`. Later starts verify the pair and provisioning
digest. Keep `.simulator` private; it is Git ignored.

From PowerShell in `C:\Users\edwar\occupancy-system-backend`, set the
session-only configuration and enter a test password without writing it to a
source file:

```powershell
$env:EM1_SIM_POSTGRES_DB = 'em1_sim_desktop'
$env:EM1_SIM_POSTGRES_ISOLATED = '1'
$secret = Read-Host 'Simulator administrator password (12+ characters)' -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
try { $env:EM1_SIM_ADMIN_PASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
$random = [byte[]]::new(48)
$generator = [Security.Cryptography.RandomNumberGenerator]::Create()
try { $generator.GetBytes($random) }
finally { $generator.Dispose() }
$env:EM1_SIM_JWT_SECRET = [Convert]::ToBase64String($random)
.\.venv\Scripts\python.exe node_simulator.py --em1-desktop-harness --storage .simulator\em1-desktop --initialize --port 5001
```

`--initialize` is **only** for the first launch with an empty database and
empty or absent storage directory. For later launches, set the same DB name,
isolation flag, and **same administrator password**, generate a new JWT secret
as above, then omit `--initialize`:

```powershell
.\.venv\Scripts\python.exe node_simulator.py --em1-desktop-harness --storage .simulator\em1-desktop --port 5001
```

The harness migrates through `e5f1a1b2c3d4`, provisions matching backend
Room/RoomDevice/radio metadata and the `sim-desktop-admin` account using the
normal password hash, and starts the HTTP server before the Bridge and node
status workers. Wait for `Isolated EM1 simulator` and `sim>` before starting
the desktop. The desktop uses configured base URL
`http://127.0.0.1:5001` for both REST and Socket.IO. No separate Flask,
Bridge, simulator, or migration command is needed. A changed JWT secret
invalidates tokens from the previous process; log in again after restart.

If port 5001 is occupied, choose another loopback port with `--port N` and
configure the desktop to match. Startup errors stop created workers and close
the listener; the database and storage are retained. Do not run two harnesses
against one pair. Type `quit` or press Ctrl+C to stop workers, Bridge, and
HTTP server. Restarting with the same pair retains database and node JSON
state, including unresolved emergencies and STOP tombstones. Cleanup is
manual: after verifying the harness is stopped and the ownership marker
matches the intended DB and directory, use pgAdmin to drop **only** that
disposable database and remove **only** its paired storage directory.

The terminal controls from the standalone mode remain available: `status`,
`button N`, `online/offline N`, `restart N`, `bridge-restart`, status changes,
frame drop/delay/duplicate/reorder, `reject-stop N`, signed frame injection,
and administrator lifecycle commands. These affect simulated nodes only.

## Desktop REST contract

All routes below use the same base URL and JSON. Administrative routes
require `Authorization: Bearer <access_token>`. Never persist access or
refresh tokens in the simulator storage directory.

| Purpose | Method and path | Request or result |
| --- | --- | --- |
| Login | `POST /api/auth/login` | `{"username":"sim-desktop-admin","password":"<entered test password>"}`; returns `access_token`, `refresh_token`, expiry fields, and `user` |
| Rotate tokens | `POST /api/auth/refresh` | Bearer **refresh** token; returns a new access and refresh pair |
| Rooms | `GET /api/rooms` | Use returned `room_id` values for selected recipients |
| Advisory eligibility | `GET /api/admin/em1/rooms/{room_id}/eligibility` | `room_id`, `device_id`, `eligible`, `conflict_reasons`, `live_publication_enabled:false` |
| Publish in this harness only | `POST /api/admin/em1/simulator/broadcasts` | `{"message_text":"Evacuate","target_room_ids":[1,2]}`; optional `supersedes_broadcast_id`; returns EM1 detail, HTTP 201 |
| EM1 history | `GET /api/admin/em1/broadcasts?limit=25&offset=0` | Bounded list; optional `schedule_state=ACTIVE|HELD|CLOSED` |
| Detail | `GET /api/admin/em1/broadcasts/{broadcast_id}` | Authoritative broadcast and target projections |
| Individual Resolve or Cancel | `POST /api/admin/em1/broadcasts/{broadcast_id}/targets/{target_id}/resolve` or `/cancel` | `{"reason":"..."}` |
| Resolve All | `POST /api/admin/em1/broadcasts/{broadcast_id}/resolve-all` | `{"reason":"..."}`; inspect each target result |
| Hold, Resume, prepare correction | `POST /api/admin/em1/broadcasts/{broadcast_id}/hold`, `/resume`, or `/prepare-correction` | `{"reason":"...","expected_version":N}` |
| STOP recovery | `POST /api/admin/em1/commands/{command_id}/recover` | `{"reason":"..."}`; same logical STOP ID, new attempt |

Every mutating EM1 request above requires a unique
`Idempotency-Key: <opaque string>` header; retry an identical request with
the **same** key. A different body with a reused key conflicts. Publication
accepts 1–60 UTF-8 **bytes** and selected room IDs; it atomically reserves
all eligible targets or rejects the whole request. JSON request bodies are
limited to 1024 bytes. Publication returns 400 for invalid fields or length,
401 for absent/invalid login, 403 for nonadministrators, 409 for reservation,
correction, legacy-exposure or idempotency conflicts, and 413 for oversized
bodies. Other administrator actions use the same standard
`{"error":"..."}` error form. Versioned actions return 409 if the
`expected_version` is stale; refresh detail and retry with a **new** key.

EM1 history is sorted by descending `broadcast_id`. `limit` defaults to 25
and must be 1–100; `offset` defaults to 0 and must be 0–100000. The response
has `items`, `total`, `limit`, `offset`, and `has_more`. Each item contains
`broadcast_id`, `protocol_mode:"EM1"`, `message_text`, `schedule_state`,
`version`, `created_at`, `created_by`, `supersedes_broadcast_id`,
`replacement_broadcast_id`, `target_count`, `delivery_counts`,
`unresolved_count`, `released_count`, `termination_pending_count`, and
`outcome_counts`. The dedicated list excludes LEGACY broadcasts.

Example history response (one item shown):

```json
{
  "items": [{
    "broadcast_id": 42, "protocol_mode": "EM1", "message_text": "Evacuate",
    "schedule_state": "ACTIVE", "version": 1,
    "created_at": "2026-12-12T02:00:00+00:00", "created_by": 7,
    "supersedes_broadcast_id": null, "replacement_broadcast_id": null,
    "target_count": 1,
    "delivery_counts": {"pending": 0, "dispatched": 0, "acknowledged": 1, "failed": 0},
    "unresolved_count": 1, "released_count": 0, "termination_pending_count": 0,
    "outcome_counts": {"resolved": 0, "cancelled": 0}
  }],
  "total": 1, "limit": 25, "offset": 0, "has_more": false
}
```

Detail returns `broadcast_id`, `schedule_state`, `version`, `message_text`,
correction links and readiness, `available_actions`, `conflict_reasons`, and
`targets`. Each target exposes `target_id`, `room_id`, `device_id`, version,
delivery and reservation states, administrative intent, final outcome,
termination evidence, independent acknowledgment records, available actions,
and command summaries with attempt outcomes. It does **not** include radio
keys, HTTP device keys, claim tokens, or raw authenticated frames. Use detail
after every mutation and realtime hint; a 200 operation response can mean
STOP is still pending. A node is safely resolved only when its reservation is
`RELEASED` with appropriate termination evidence.

An abbreviated publication/detail response illustrates the key fields; the
actual `targets` entries also contain timestamps, versions, actions,
acknowledgments, and command attempt summaries:

```json
{
  "broadcast_id": 42, "schedule_state": "ACTIVE", "version": 1,
  "message_text": "Evacuate", "supersedes_broadcast_id": null,
  "replacement_broadcast_id": null, "correction_ready": false,
  "available_actions": ["RESOLVE_ALL", "HOLD", "PREPARE_CORRECTION"],
  "conflict_reasons": ["ORIGINAL_UNRESOLVED"],
  "targets": [{
    "target_id": 61, "room_id": 1, "device_id": "EM-SIM-1",
    "delivery_status": "PENDING", "reservation_state": "UNRESOLVED",
    "intent": null, "final_outcome": null, "termination_evidence": null
  }]
}
```

## Realtime contract

Connect Socket.IO at the same origin and default namespace `/`, sending
`{"access_token":"<JWT access token>"}` in the Socket.IO connect auth
payload. A missing, expired, revoked, or nonadministrator token is rejected.
Reconnect with a current access token after refresh or harness restart.
The server emits `emergency.broadcast_updated` for persisted delivery changes
and `emergency.lifecycle_updated` for persisted lifecycle changes. Emission is
post-commit and best effort. Both use:

```json
{"event_id":"uuid","schema_version":1,"timestamp":"UTC ISO 8601","data":{}}
```

Delivery `data` includes `broadcast_id`, `target_id`, `room_id`, `device_id`,
`previous_status`, `current_status`, dispatch/acknowledgment/change times,
and `delivery_progress` counts. Lifecycle `data` includes `broadcast_id`,
`change`, and `target_ids`. Treat events as refresh hints: fetch detail or
the list after an event or reconnection, and let REST be authoritative.

The harness verifies the software path with dummy credentials and persisted
simulator state. Physical button behavior, real radio timing, hardware alarm
failsafe, power-loss persistence, and operational key provisioning remain
unverified on physical hardware. Live EM1 publication and physical radio
transmission remain disabled.
