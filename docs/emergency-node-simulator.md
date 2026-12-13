# EM-FIX-05.2.2 bidirectional node simulator

**Current policy supersedes historical button termination below:** `button N`
toggles assistance only. Desktop Resolve or Cancel initiates STOP, and the node
automatically ACKs authenticated ALERT and STOP commands.

The existing `NodeSimulator` status workers, occupancy/PIR status updates,
assistance, heartbeat processing and original terminal menu remain available.
The explicit EM1 mode composes those workers with five persistent simulated
Room Nodes, an in-memory duplex Gateway and the actual `EmergencyBridge`.
It uses local Flask gateway requests with dummy device credentials. It opens
no network listener, makes no external backend requests and opens no serial
hardware. No simulator component publishes emergencies or writes emergency
database records directly. The harness provisions isolated rooms, devices,
administrator metadata and dummy radio key versions only.

## Launch

From the repository root in the existing virtual environment:

```powershell
.venv\Scripts\python.exe node_simulator.py --em1-simulation --storage .simulator\em1
```

Use an empty directory initially. Subsequent launches reuse that simulator's
`dummy-provisioning.json`, `backend.sqlite`, and five node JSON files. The
`.simulator` directory is ignored by Git. Other storage paths are supported;
keep them separate from operational files. Provisioning contains generated
dummy radio and HTTP keys and must not be used with real devices. Keys are
never displayed. The backend is constructed with TESTING and the EM1 gate
explicitly enabled, and its database URI overrides the normal database.
The harness uses `create_all` only on this dedicated simulator database;
migration verification remains a separate backend test responsibility.

The original simulator starts with:

```powershell
.venv\Scripts\python.exe node_simulator.py
```

The EM1 console supports `status`, `online N`, `offline N`, `occupied N`,
`available N`, `help N`, `clear N`, `button N`, `restart N`, `bridge-restart`,
`drop ALERT`, `drop STOP`, `drop ACK`, `drop REPORT_RECEIPT`, `delay SECONDS`,
`duplicate on`, `duplicate off`, `inject BASE64`, and `quit`. N is 1–5.
Drops affect the next matching frame. Delay is 0–60 seconds and applies to
queued Gateway responses. `inject` accepts a captured signed frame; a changed
tag or old nonce exercises rejection. The console has no publication control:
backend-side scenario seeding and full acceptance scripts belong to 05.2.3.
The supplied automated tests seed an isolated internal broadcast through the
existing backend service, then use the actual Bridge and gateway routes.

## Node behavior

Each node independently validates version, opcode, address and HMAC before
processing a frame. Authenticated CHALLENGE_REQ receives a node challenge
echoing the request nonce. Repeated requests reuse a live challenge; challenge
capacity is bounded at 16. The configurable lifetime defaults to two seconds
using a monotonic clock. Freshness tokens combine a persistent 32-bit boot
epoch with a per-boot counter. Restart increments and persists the epoch and
discards outstanding challenges. An authenticated command must consume a
matching live challenge. Exact wire retries in the same boot return a cached
ACK without repeating activation; terminated ALERTs never reactivate.

ALERT stores its immutable command identity/message and activates one alarm.
A different active alert or a tombstoned ALERT returns REJECTED_BUSY. STOP
stores a tombstone for the referenced ALERT, stops only that identity, and
returns STOPPED. STOP before a delayed ALERT prevents subsequent activation;
an old STOP cannot stop a newer alert. Command identity/payload conflicts are
rejected. Fresh retries of the same logical command retain deduplication.

The physical button stores a termination tombstone and a signed
LOCAL_TERMINATED frame with persistent event identity before transmission.
The exact pending frame survives restart and retries with exponential backoff
from one to 30 seconds. Only an authenticated receipt matching command ID,
nonce and event payload removes it. The simulator never fabricates backend
resolution. Node JSON state is written to a temporary file, flushed/fsynced,
and atomically replaced before returning ACKs. Restart restores an active
simulated alert. This host-filesystem model is not an Arduino EEPROM design;
single-process ownership of each node state file is required. Persistent
tombstone/history pruning is deliberately not implemented.

## Gateway and correlation

The duplex Gateway routes untouched frames by radio address. Its delayed
output heap is bounded at 128 lines. TX_DONE means simulated transport
delivery, even if the node subsequently rejects authentication or a fault
drops node processing. Offline/unmapped recipients produce TX_ERROR for
ALERT/STOP. CHALLENGE and REPORT_RECEIPT exchanges do not generate command
transmission reports, which would otherwise be confused with the ALERT or
STOP sharing that ID. ACK/report forwarding uses the approved RX envelope.

The Bridge continues to suppress attempt attribution after generation one:
command-only TX reports cannot identify an attempt. A lost-ACK test verifies
that the retried authenticated node ACK is accepted while the ambiguous
second TX report is left unattributed. A future negotiated serial envelope
version should carry a Bridge exchange ID bound to attempt ID, claim
generation and frame hash; TX_DONE/TX_ERROR must echo it. Retain existing
envelopes only for peers without that capability, with current conservative
behavior. No serial or radio wire contract changed in this phase.

## Verification and next phase

Tests cover five-node routing, invalid/expired challenges, ALERT deduplication,
BUSY, STOP ordering and tombstones, physical reports and signed receipts,
persistence-before-ACK interruption, active/report restart recovery,
offline/drop/delay/duplicate faults, lost ACK with ambiguous TX reports,
local console startup, actual Bridge/backend API integration and the existing
legacy simulator/upstream tests. These are isolated host tests, not physical
radio tests. Full scenario acceptance across backend, Bridge and simulator
remains EM-FIX-05.2.3; that phase should add sustained multi-node fault schedules,
backend restart, database migration-based harness setup, and acceptance-level
audit/reservation assertions. Physical firmware/button semantics, timing,
operational provisioning and live publication remain disabled or unverified.

Final verification: 36 focused simulator/Bridge/upstream tests passed; the
complete ordinary suite passed 296 tests with 24 PostgreSQL-only skips. Those
skips require explicitly configured isolated PostgreSQL fixtures and were not
rerun for this simulator phase. Focused Ruff, Python compilation and
`git diff --check` passed. The final console status-forwarding adjustment also
passed its isolated startup smoke test. No physical hardware testing occurred.
