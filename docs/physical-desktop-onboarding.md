# Physical Room Node onboarding from the Desktop

This workflow uses the existing administrator login, staged enrollment,
firmware USB configuration, possession proofs, and Gateway Bridge. The backend,
Desktop, PostgreSQL, and Gateway Bridge must run on the same Windows computer
for automatic manifest handoff. No Internet connection is used.

## One-time local setup

- Keep the existing development physical-preparation and dynamic-credential
  gates enabled. This does **not** enable operational EM1 publication or physical
  emergency transmission. Controlled downlink still needs its separate backend,
  Gateway host, and firmware gates.
- Set `PHYSICAL_GATEWAY_MANIFEST_DIR` to a private local directory shared by the
  backend and Gateway Bridge. If omitted, both use the backend repository's
  `.simulator` directory. The backend restricts the directory to its Windows
  account before writing a new manifest. Run both processes under that account
  or grant only the required Gateway service account read access.
- Start the Gateway Bridge once with its Gateway USB port, for example:
  `python -m tools.physical_gateway --run --port COM3`
  The Bridge now watches the shared manifest directory and adds newly activated
  Room Nodes without a restart. If the USB Gateway disconnects, the running
  Bridge waits for the same port and reconnects without a new sign-in. It
  has no fixed enrollment count limit; shared-radio throughput must be
  validated as nodes are added. The existing
  `--manifest` and `--manifest-dir` options remain supported. It uses the
  administrator session entered at startup and rotates that session's refresh
  token in memory; it does not store the password.
- Existing DEV009/DEV010 manifests remain valid. Place their private manifests
  in the shared directory once if moving them to the single-computer setup.
  Do not repeat device provisioning or erase their EEPROM.

## Administrator workflow

1. In Device Management, add a Room Node and choose its available room.
2. Select the pending node, then **Set Up Device → Provision Device**.
3. Connect the Room Node by USB. Select its detected serial port and confirm
   the physical device. Select **Set Up Device**. The backend verifies its USB
   identity, installs the staged configuration if needed, verifies the radio
   credential, and writes the private Gateway manifest. Keys never appear in
   the Desktop or HTTP response.
4. Keep the Gateway Bridge running. It discovers the manifest, proves HTTP
   credential possession, and then waits for activation. The Desktop status
   updates automatically.
5. When both checks are complete, select **Activate**. The Bridge adds the node
   to its existing shared Gateway connection on its next scan. Open **Check
   Connection** to distinguish private configuration, live Gateway routing,
   and an actual Room Node heartbeat. If the private configuration is missing,
   **Check Connection** restores it from the same verified enrollment without
   changing credentials or EEPROM. Confirm heartbeat,
   occupancy, and assistance before a separately authorized EM1 test.

Activation confirms verified credentials and registration. It does not confirm
that the Room Node is online. The device remains UNKNOWN until a valid status
packet reaches the Bridge and the backend records its first heartbeat. If the
Gateway is connected but its Bridge process has stopped, connecting USB alone
does not start that process; configure the Bridge for automatic system startup
on the dedicated Windows computer.

If USB setup is interrupted, reconnect the **same** Room Node and repeat Set Up
Device. The backend checks the firmware identity and reuses the same staged
enrollment and private manifest. A different configured node or conflicting
manifest is rejected. An unprovisioned Arduino has no hardware-unique
cryptographic identity, so the administrator must still verify the selected
USB port and physical node before installation.

The previous two-computer arrangement remains available: run the USB step on
the backend laptop and securely transfer the resulting private manifest to the
Gateway laptop. Automatic transfer and hot reload work when the Gateway Bridge
can read the same local manifest directory.

Existing DEV011 was created by the first Desktop USB installer under a private
hashed filename. That file is valid and remains in place. New device IDs made
of letters, digits, underscores, or hyphens use a readable
`physical-gateway-<device-id>.json` filename. The loader accepts both forms.
