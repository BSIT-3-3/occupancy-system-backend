# Local development workflow

The existing `.env` is configured for explicit dynamic EM1 simulation against
local `dbrooms` at migration `f4e8c2a19b67`. Flask TESTING stays off. The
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
conflicts. Choose **Provision Device**, then **Install on Simulator** to authorize
configuration. The simulator discovers the staged enrollment and submits
authenticated HTTP and radio proofs. After the dialog reports verification,
choose **Activate**. Wait for discovery and heartbeat, then check device
monitoring. Rotation, cancellation, and deactivation are also administered
from this dialog. Never copy radio keys into the desktop or logs.

The reviewed LEGACY emergency test rows were deleted after a restore-verified
private backup. DEV001 and DEV002 can now enter the same dynamic provisioning
flow as other registered devices. Their older HTTP key mappings remain as a
temporary fallback for existing occupancy and assistance traffic until their
replacement credentials are activated and verified. New devices receive
versioned credentials through Provisioning; do not add room-specific keys.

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
   `button ROOM` toggles assistance only and never terminates an emergency.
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
automated acceptance path. The normal WinForms workflow still requires manual
administrator sign-in and UI verification; automated tests do not establish
that a physical Room Node is ready for deployment.
