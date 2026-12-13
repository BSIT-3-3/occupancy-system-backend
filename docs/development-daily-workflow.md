# Local development workflow

The existing `.env` is configured for explicit dynamic EM1 simulation against
local `dbrooms` at migration `d2a7c1e9f405`. Flask TESTING stays off. The
simulator uses `SimulatedGateway`; neither physical serial transmission nor
operational EM1 publication is enabled. The private agent, enrollment secrets,
node state, and backup stay under the ignored `.simulator` directory.

Start from the backend directory in two terminals:

```text
python server.py
python node_simulator.py
```

Then open the existing WinForms application and sign in with an existing
administrator account. The backend listens on loopback port 5000. The
simulator discovers devices every two seconds and may initially show zero
active nodes. No isolated harness, database, or second administrator is
required for daily manual testing.

## Provisioning a newly registered simulated node

In Device Management, add a device in an active, unused room, select
`SIMULATED`, then open **Provisioning**. Review missing requirements and EM1
conflicts. Choose **Provision**, then **Install on Simulator** to authorize
configuration. The simulator discovers the staged enrollment and submits
authenticated HTTP and radio proofs. After the dialog reports verification,
choose **Activate**. Wait for discovery and heartbeat, then check device
monitoring. Rotation, cancellation, and deactivation are also administered
from this dialog. Never copy radio keys into the desktop or logs.

DEV001 and DEV002 have existing HTTP credentials and registered rooms, but
their historical LEGACY exposure blocks provisioning. The exact cleanup
proposal is in `docs/development-legacy-cleanup-proposal.md`. No cleanup has
been authorized or applied. Other existing devices have missing credentials
or registration conditions; do not alter them to bypass the guard.

## Manual acceptance checklist after an eligible node is active

1. Confirm occupancy, assistance, heartbeat, and connectivity from the
   simulator still appear in the desktop.
2. Open Emergency Control. Review eligibility reasons. Select an eligible
   room, enter 1–60 UTF-8 bytes, and send. Verify the history and target
   detail refresh without a manual reload.
3. In the simulator, use `status` to confirm the alarm state. Use **Resolve**
   in the desktop and confirm it shows termination pending until the verified
   STOP acknowledgment arrives. Check `status` again for alarm off.
4. Repeat with **Cancel** and **Resolve All** on suitable separate broadcasts.
   Use `button ROOM` to exercise simulated physical termination.
5. Use `offline ROOM`, `online ROOM`, `restart ROOM`, `bridge-restart`, and
   documented fault controls to verify pending/unknown states, recovery,
   deduplication, and STOP tombstones. Review authoritative target detail
   after each action.
6. Test Hold, Resume, correction readiness, and linked replacement only as
   permitted by the displayed backend actions. Confirm a second unresolved
   emergency to the same node is rejected.
7. For an uncertain desktop mutation, inspect history first, then use
   **Retry uncertain request**. It reuses the original payload and key.

The isolated harness and disposable PostgreSQL test runners remain the
automated acceptance path. No authenticated WinForms emergency flow on the
main database has been claimed yet because its approved DEV001/DEV002 nodes
remain blocked and no administrator sign-in was supplied for this execution.
