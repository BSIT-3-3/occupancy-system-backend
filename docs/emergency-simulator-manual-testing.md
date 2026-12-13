# EM-FIX-05.2.3: manual EM1 simulator test on Windows

**Current policy supersedes the historical button scenario below:** `button N`
toggles assistance only. Resolve or Cancel through the administrator desktop;
the node automatically ACKs authenticated STOP. Local emergency termination
reports are rejected.

This procedure uses only dummy identities and a separate test database. The
console starts the Flask backend and Gateway Bridge **inside the same process**;
it opens no HTTP listener or serial port. Live publication and physical radio
transmission remain disabled. `publish` is an isolated internal test action,
not an operational API endpoint. Use a new, empty storage directory and a new
PostgreSQL database. Do not point this console at the normal application DB.

For the loopback REST and Socket.IO harness intended for future WinForms
integration, use [EM-FIX-05.3.2 desktop simulator setup](emergency-desktop-simulator-harness.md)
instead. It has a separate first-use ownership check and startup command.

## One-time setup

1. Install PostgreSQL with pgAdmin, Python and the backend's existing virtual
   environment. Open a terminal in `C:\Users\edwar\occupancy-system-backend`.
   The repository `.env` must contain working `DB_HOST`, `DB_PORT`, `DB_USER`,
   and `DB_PASSWORD` for this local PostgreSQL instance. Use a database role
   allowed to create and migrate a separate test DB. You do not need to print
   or copy the password into a command.
2. In pgAdmin, connect to the **postgres** maintenance database, open Query
   Tool and run exactly:

   ```sql
   CREATE DATABASE em1_sim_manual;
   ```

   If that name already exists, use a different new name beginning
   `em1_sim_`; never reuse a database whose contents matter. The console
   refuses a database name without this prefix and the isolation flag.
3. Use an empty directory for simulator state, such as `.simulator\em1-manual`.
   Do not create or edit `dummy-provisioning.json` by hand. The console
   generates five distinct device IDs, radio addresses, 32-byte dummy radio
   keys and dummy HTTP device keys, then provisions matching backend Room and
   RoomDevice records and active radio key metadata. The files contain dummy
   secrets, so keep this directory private and never copy it to a deployment.

## Each testing session

In **Command Prompt** from the repository root, set the isolated database and
launch the simulator:

```bat
set EM1_SIM_POSTGRES_DB=em1_sim_manual
set EM1_SIM_POSTGRES_ISOLATED=1
.venv\Scripts\python.exe node_simulator.py --em1-simulation --storage .simulator\em1-manual
```

On first launch the console applies the complete Alembic migration history
through the current EM1-only migration head to this database. Later launches apply the same
revision without dropping data. It creates an isolated `sim-admin` account
with disabled password login and an in-process administrator session. It
starts five node status workers, the simulated duplex Gateway and the actual
Bridge. There is no separate backend start or migration command. Wait for
`Isolated EM1 simulator` and the `sim>` prompt. If startup fails, fix the
PostgreSQL connection or use a fresh isolated database; do not switch to the
normal DB. A plain `node_simulator.py` launch uses the dynamic development
simulator, not this isolated test.

At `sim>`:

```text
status
publish 1
detail 1
resolve 1 1
detail 1
status
```

`publish 1` prints the actual **Broadcast ID** and **target ID**; use those
values in later commands (they may differ from `1`). The Bridge normally
polls within two seconds. `status` should show node 1's alarm and active ALERT
after delivery. `detail BID` calls the administrator REST projection using
the local Flask test client. Look for `ACKNOWLEDGED` delivery and
`UNRESOLVED` reservation while active. `resolve BID TID` calls the real admin
Resolve route. It creates/reuses STOP; the node verifies it and returns a
signed STOPPED ACK. On success, `status` shows `alarm False` and `detail BID`
shows `RELEASED`, `RESOLVED`, `STOP_ACK`. Resolve does not release immediately
when a STOP response is missing.

To try the physical button on another eligible node:

```text
publish 2
status
button 2
detail BID
status
```

Wait for node 2 to activate before `button 2`. The button persists a local
termination and sends an authenticated `LOCAL_TERMINATED` report. The Bridge
relays it to the backend and returns its signed `REPORT_RECEIPT`. The terminal
state is `RELEASED`, `RESOLVED`, `PHYSICAL_REPORT`, subject to any outstanding
administrator STOP. `button` on an inactive node has no effect.

Other commands are `publish 1,2`, `resolve-all BID`, `cancel BID TID`, `recover CID`,
`hold BID VERSION`, `resume BID VERSION`, `correction BID VERSION`,
`online N`, `offline N`, `occupied N`, `available N`, `help N`, `clear N`,
`restart N`, `bridge-restart`, `drop ALERT`, `drop STOP`, `drop ACK`,
`drop REPORT_RECEIPT`, `reject-stop N`, `delay SECONDS` (0–60), `duplicate on/off`,
`ack-first on/off`,
`inject BASE64`, `detail BID`, `status`, and `quit`. N is 1–5. A `drop` command
affects the next matching frame. `VERSION` comes from the latest `detail`
projection. Commands that conflict with the one-unresolved-emergency rule
print a rejection and leave the console running. `inject` is for captured
signed test frames; malformed or stale frames should not activate an alarm.
`ack-first on` makes the Gateway deliver a node ACK before its TX_DONE report;
`ack-first off` restores the normal simulated order.

For example, `drop STOP`, then `resolve BID TID` leaves the reservation
unresolved until a retry produces a verified STOP ACK. `offline N` prevents
node communication; `online N` restores it. `restart N` recreates that node
from its JSON file. `bridge-restart` recreates the in-process Bridge and
Gateway; it does not reset backend or node state. No ordinary console command
directly edits an emergency status row.

To test administrator STOP recovery, use `reject-stop N` while an alarm is
active, then `resolve BID TID`. The next signed STOP is rejected by the
simulated node and the alarm/reservation remain active. Use `detail BID` to
find the STOP command ID (CID), then `recover CID`. That calls the real
administrator recovery route. A new attempt with a fresh token should
terminate the node; `detail BID` should show the earlier rejected attempt and
the later STOPPED attempt. Do not treat a rejection as termination.

`detail BID` is the supported REST verification in this local harness. It
prints HTTP status and JSON without exposing a network listener. A `200`
response means the admin projection was fetched; inspect the per-target
delivery, command attempts, termination evidence and reservation fields.
The automated acceptance tests additionally verify actual authenticated
Socket.IO notifications. The console does not include an interactive socket
inspector.

## Shutdown, restart and cleanup

Type `quit` or press Ctrl+C. The console stops its workers and Bridge. Restart
with the same environment and storage path to verify node JSON persistence.
Use the **same database and storage together**; the node files and database
share command identities. Never run two console instances against the same
storage directory or database at once. A fresh run should use both a new
`em1_sim_...` database and a new empty storage directory.

Only after you no longer need this isolated test data, close the console,
connect pgAdmin Query Tool to the **postgres** maintenance database, and run:

```sql
DROP DATABASE em1_sim_manual;
```

Delete only the matching `.simulator\em1-manual` directory using File
Explorer. Check both names before deleting. Do not drop the application's
existing development database.

This host simulator validates the software protocol and lifecycle. Physical
button behavior, radio timing, hardware alarm duration/failsafe, power-loss
storage and operational key provisioning still require firmware and hardware
verification.
