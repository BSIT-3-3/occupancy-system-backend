# EM-FIX-05.2.3 simulated end-to-end acceptance

Current policy update: the physical-button termination scenario below is
historical. The simulator button now toggles assistance and cannot release an
emergency reservation. Desktop Resolve or Cancel requires verified STOP ACK
after possible ALERT exposure.

## Environment and trust boundary

The automated acceptance run used newly generated `phase7832_races_em523_...`
PostgreSQL databases on the existing local instance. The runner created each
database, ran the selected tests, terminated only connections to that generated
database and dropped it. The full Alembic history was applied through
`e5f1a1b2c3d4`; the migration/model drift check passed. No existing application
database, operational device or historical legacy blocker was used or cleared.

The PostgreSQL end-to-end fixture provisions five distinct RoomDevices and
rooms (`E2E-1` through `E2E-5`), radio addresses 1–5, active key-version
metadata, distinct dummy 32-byte radio keys and dummy HTTP device keys. It
uses the migrated backend, a real administrator test session, the actual
device-scoped gateway HTTP routes through a local Flask test-client adapter,
the production `EmergencyBridge` runtime, `SimulatedGateway` duplex transport
and five persistent `SimulatedNode` instances in an isolated temporary
directory. The adapter makes actual route calls and does not return invented
ACKs. Node ACKs and LOCAL_TERMINATED reports originate from the simulator,
are radio authenticated and travel back through the Gateway and Bridge. Tests
do not directly edit emergency state to claim delivery or resolution.

The manual console now supports a separately named `em1_sim_...` PostgreSQL
database. It applies migrations on first use, creates its own `sim-admin`
session and generates five consistent dummy device/radio identities. The
console runs backend, Bridge, Gateway and nodes in one local process with no
HTTP listener. Its `publish` command is a test-only call to the internal
publication service. The ordinary application still has no live EM1
publication endpoint; the Bridge rejects physical `SerialDuplexTransport` in
EM1 mode. No physical serial or radio transmission was enabled.

## End-to-end results

Ten PostgreSQL tests in `test_emergency_e2e_postgres.py` exercise the actual
backend → gateway API → Bridge → duplex Gateway → node → authenticated return
path; an eleventh verifies migration-based console startup. The following
behaviors passed:

| Area | Observed acceptance evidence |
| --- | --- |
| Delivery | Multi-node publication to three addresses, independent ACKNOWLEDGED states and alarms, no alarm on untargeted nodes, disjoint publication allowed, same-device unresolved publication rejected, reuse after release. |
| Remote termination | Individual Resolve and Resolve All create STOP; signed STOPPED ACKs turn off alarms, finalize RESOLVED/STOP_ACK and release reservations. |
| Physical termination | Button persists and sends LOCAL_TERMINATED; backend authenticates it and returns a signed REPORT_RECEIPT. Lost first receipt causes report retry; final evidence is PHYSICAL_REPORT. |
| Cancellation | NEVER_PERMITTED cancellation finalizes without STOP; after exposure, Cancel remains unresolved until signed STOPPED and finalizes CANCELLED/STOP_ACK. |
| Hold and correction | Hold blocks new ALERT, keeps an already active alarm, Resume restores eligibility, five-minute ALERT expiry continues during Hold, STOP works during Hold; full-broadcast correction blocks replacement until all original reservations release and preserves original command/message. |
| Conservative faults | Dropped ALERT, dropped STOP, lost STOP ACK, offline claim, lease/ACK timeout and delayed/duplicate ACK before TX_DONE all retained the reservation until valid evidence. Retry created a new attempt; no false release was observed. |
| Ordering and restart | Node JSON restored an active alarm and later STOP tombstone. Delayed old ALERT could not reactivate after STOP; replayed old STOP could not stop a newer alert. Concurrent button and administrator Resolve produced one admin acknowledgment and at most one STOP, with a final verified outcome. |
| STOP recovery | One-shot simulated authenticated REJECTED_BUSY kept alarm/reservation; administrator recovery reused the STOP command ID, kept the rejection attempt, issued a fresh token and ended only after the later STOPPED ACK. |
| Realtime and REST | An authenticated Socket.IO administrator received version-1 `emergency.lifecycle_updated` hints after committed publication/ACK/termination. Payloads contained only `broadcast_id`, `change`, `target_ids`; REST and persisted state were checked as the source of truth. |

The one-shot `reject-stop N` and `ack-first on/off` fault controls were added to
the simulator; they never create backend ACK records. The console now reports
a service-level publication conflict and stays interactive. A migration-based
console startup failure caused by assuming the ADMIN role was absent was
corrected by creating `sim-admin` independently of role seeding. These are
isolated harness/simulator changes; no database schema or public API changed.

## Supporting coverage and remaining test limits

The existing Bridge, simulator, gateway, operations and PostgreSQL tests cover
invalid authentication tags, stale/replayed challenges, duplicate command
deduplication, STOP-before-ALERT tombstones, old STOP after a new alert,
permitted-frame and lease expiry, three exhausted automatic attempts with an
unresolved reservation, late authenticated ACKs, command-only TX report
ambiguity, Bridge restart after a claim, Bridge restart while a physical
report awaits receipt, and node restart after termination. Those cases are
component or backend integration tests where noted; they are **not** claimed
as additional full PostgreSQL end-to-end runs. The Bridge deliberately does
not attribute a command-only TX report to a later retry attempt because the
serial envelope cannot distinguish attempt generations.

The ordinary regression suite also includes occupancy, assistance,
heartbeat, online/offline reconciliation, existing upstream parser,
authenticated Socket.IO and refresh-token tests. The manual console composes
legacy status workers with active EM1 polling. No sustained load benchmark or
measured upstream latency under prolonged backend outage was run; queue bounds
and worker separation are verified by Bridge tests. Backend process restart
against the same migrated PostgreSQL database was not separately scripted;
the services have no process-local emergency state, but that assertion still
needs an operational restart rehearsal before deployment. The simulator JSON
files require single-process ownership and must be kept paired with their
corresponding test database. Their atomic host-file writes are not a physical
node nonvolatile-storage implementation. Manual interactive use was documented
and console startup/control commands were tested; a person has not yet
performed the manual walkthrough.

## Verification record

- Complete ordinary backend `pytest -q`: **299 passed, 35 skipped**. All skips
  require an explicitly isolated PostgreSQL URL.
- PostgreSQL emergency/database/device matrix in a generated disposable DB:
  **31 passed**, including the 11 new acceptance/console cases and the
  migration/model drift check.
- PostgreSQL refresh-auth matrix in a separate generated disposable DB:
  **4 passed**. Its fixture creates an un-namespaced ADMIN role, so combining
  it with the emergency matrix in one database caused four setup collisions;
  no application defect was inferred. Running each fixture group in its own
  database produced 35 PostgreSQL passes and no remaining skips.
- Focused Ruff on simulator, Bridge and acceptance files: passed. Python
  compilation of the changed modules/tests: passed. `git diff --check`:
  passed. The existing migration emits a Flask-SQLAlchemy `get_engine`
  deprecation warning; migration and drift checks still pass.

## EM-FIX-05.3 handoff and deployment gates

The desktop can use the existing administrator projections and lifecycle
routes in `api/emergency_command/routes.py`: GET
`/api/admin/em1/broadcasts/{id}`, POST target Resolve/Cancel, Resolve All,
Hold, Resume, correction preparation and STOP recovery. It must send
idempotency keys and expected versions where required, refresh the REST
projection after best-effort Socket.IO `emergency.lifecycle_updated` hints,
and show unresolved/STOP_PENDING or uncertainty honestly. The event is a
refresh hint, not proof of physical actuation. Consult
`docs/emergency-administrator-lifecycle.md`, `docs/emergency-gateway-em1.md`
and `docs/emergency-em1-protocol.md` for the exact contracts. There remains
no operational EM1 publication route; desktop work must respect that gate.

The software path is ready for **desktop integration against an isolated
simulator**, with the documented manual walkthrough as the next human check.
It is not ready for live publication or hardware deployment. Existing legacy
eligibility blockers remain untouched. Physical button semantics, radio
timing and packet loss, alarm duration/local failsafe/restart, durable node
deduplication storage, operational radio key provisioning and a correlated
serial TX report format require separate hardware and deployment validation.
No changes to the desktop, firmware or production deployment were made here.

The beginner Windows walkthrough is in
`docs/emergency-simulator-manual-testing.md`.
