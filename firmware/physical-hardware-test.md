# Controlled physical Room Node test

The backend and desktop stay on the original laptop. The Gateway is USB
connected to the second laptop. Temporarily connect the Room Node by USB to
the original laptop for its one-time radio credential installation. The raw
radio key remains on the backend laptop and node. The Gateway laptop receives
only an HTTP key and routing in a private manifest. An authenticated SSH local
port forward joins the second laptop to the backend's loopback port 5000.

The [Room Node](room_node_em1/room_node_em1.ino) and
[Gateway](lora_gateway_em1/lora_gateway_em1.ino) sketches retain the original
Nano wiring, PIR, assistance-only button, LCD, RGB, buzzer, 433 MHz LoRa, and
seven-second status reports. A node automatically ACKs authenticated ALERT and
STOP. Emergency termination is requested only from WinForms; the backend
requires verified STOP before releasing the reservation.

## Upload and provision

1. Install Arduino AVR Boards 1.8.8, LoRa 0.8.0, LiquidCrystal_I2C 2.0.0,
   and Crypto 0.4.0. Select Arduino Nano and the processor/bootloader version
   matching your board. Confirm SX1278 3.3 V supply and level shifting for a
   5 V Nano, and connect an antenna before powering the radio.
2. On the original laptop, keep the existing PostgreSQL `.env` development
   simulation configuration. Add `EM1_PHYSICAL_TEST_PREP_ENABLED=1` and keep
   `EM1_PHYSICAL_TEST_TRANSMIT_ENABLED=0`. Restart `python server.py`.
   `python node_simulator.py` may run alongside physical nodes.
3. Upload the Room Node sketch while its Nano is USB-connected to the original
   laptop. An unprovisioned node shows `EM1 NOT READY`. Close Serial Monitor.
4. In WinForms Device Management, register a new device in an active room,
   select **PHYSICAL**, and choose **Provision Device**. It creates a staged
   enrollment and external versioned credentials; do not use simulator install.
5. From the backend repository on the original laptop, run:

   `python -m tools.provision_physical_node --device-id YOUR-ID --port COM4 --manifest .simulator/physical-gateway-YOUR-ID.json`

   Substitute the device ID and node USB port. Enter the existing administrator
   credentials when prompted. The tool checks the database identity, writes
   two-slot EEPROM configuration, obtains the node's radio proof by USB, and
   records issuance and proof through existing APIs. It prints no key. On an
   interruption, retry the same enrollment with a new unused manifest path;
   never erase EEPROM to bypass recovery safeguards.
6. Transfer the private manifest over an authenticated channel such as `scp`
   into a private folder on the Gateway laptop. It contains the HTTP key.
   Keep it out of Git, chat, email, and shared directories.
   For multiple nodes, place their `physical-gateway-DEVICE-ID.json` manifests
   in the same private folder. The Gateway process loads provisioned manifests,
   rejects duplicate device, room, radio address, enrollment, or HTTP key
   mappings, and requires every manifest to match the same backend identity.
   Restrict the folder to the Gateway user (`chmod 700` for the folder and
   `chmod 600` for each manifest on Linux). No source edit is needed when a
   provisioned node is added.

## Verify and activate on the second laptop

1. Upload the Gateway sketch with `EM1_HARDWARE_TX_ENABLED 0` and identify its
   USB COM port. It will report `HELLO|EM1|TX_DISABLED` after USB reset.
2. Install this repository's Python dependencies on the second laptop. It
   needs no PostgreSQL connection. Start an authenticated SSH local tunnel:

   `ssh -N -L 5000:127.0.0.1:5000 YOUR-USER@ORIGINAL-LAPTOP`

   SSH server access must be enabled on the original laptop. Keep the tunnel
   open. The Gateway tool verifies the server database identity and agent
   fingerprint against the manifest; do not expose backend port 5000 to LAN.
3. From this repository on the Gateway laptop, run:

   `python -m tools.physical_gateway --manifest PRIVATE-MANIFEST-PATH --verify-http`

   Enter the existing administrator account. The Gateway proves possession
   of its HTTP credential through a one-use backend challenge.
4. On the original laptop, refresh Device Management provisioning and choose
   **Activate**. Activation requires both radio and HTTP possession proofs.
5. On the Gateway laptop, start status-only operation:

   `python -m tools.physical_gateway --manifest PRIVATE-MANIFEST-PATH --port COM5 --run`

   Move the Room Node to its test location. Check heartbeat, PIR occupancy,
   and physical-button assistance in the desktop. The Gateway uses the existing
   Bridge status handler and device HTTP authentication.

For two to five activated Room Nodes on one Arduino Gateway, use one Python
process and one USB port. In the commands above, replace `--manifest
PRIVATE-MANIFEST-PATH` with `--manifest-dir PRIVATE-MANIFEST-DIRECTORY` for
both HTTP verification and `--run`. The directory is scanned for
`physical-gateway-*.json`; leave old or inactive enrollments outside it. Each
node has its own HTTP credential, room mapping, heartbeat, occupancy, and
assistance state. The Bridge polls EM1 commands per device and serializes all
outgoing frames through the shared serial port. A slow telemetry request for
one room does not block another room's STATUS processing.

## Controlled emergency downlink

Physical publication and downlink remain disabled by default. Only after
checking supply, wiring, antenna, status reports, and a safe alarm test area,
stop the status-only Gateway. Set `EM1_PHYSICAL_TEST_TRANSMIT_ENABLED=1` on the
original backend laptop and restart it; set the same variable for the Gateway
process on the second laptop. Recompile the Gateway sketch with
`EM1_HARDWARE_TX_ENABLED=1` as an explicit compiler definition solely for
supervised local testing. In Arduino IDE, the simplest way is to temporarily
insert `#define EM1_HARDWARE_TX_ENABLED 1` immediately before the sketch's
`#ifndef EM1_HARDWARE_TX_ENABLED` block, upload, and remove that temporary
line after testing. Its source default remains 0. Start:

`python -m tools.physical_gateway --manifest PRIVATE-MANIFEST-PATH --port COM5 --run --controlled-em1-test`

For the Linux Gateway laptop, put the existing DEV009 and DEV010 manifests in
the same private directory as `physical-gateway-DEV009.json` and
`physical-gateway-DEV010.json`. With that directory at
`$HOME/.config/occupancy-gateway/manifests`, the command is:

`python -m tools.physical_gateway --manifest-dir "$HOME/.config/occupancy-gateway/manifests" --port /dev/ttyUSB0 --run --controlled-em1-test`

Use the actual Gateway USB port if it is not `/dev/ttyUSB0`. Keep the existing
SSH tunnel and the backend, Gateway host, and firmware transmission gates in
place. Status-only operation omits `--controlled-em1-test` and works with
firmware `TX_DISABLED`.

The tool requires backend test mode, Gateway host setting, and firmware
`TX_READY` readiness. The backend retains EM1 eligibility, reservations,
signed frames, claims, automatic ACK, and verified STOP. In Emergency Control,
publish to the eligible room, observe alarm and ACK, then use desktop
**Resolve** or **Cancel** and wait for verified STOP. The assistance button
never ends an emergency. If STOP outcome is uncertain, leave the reservation
unresolved and use administrator recovery.

This is a controlled hardware experiment, not operational deployment. The
2-second poll, 30-second lease, 4-second ACK timeout, three attempts, alarm
timing, radio loss, and power-loss behavior still need physical validation.
Every node currently sends periodic STATUS at a seven-second interval. Nodes
booted simultaneously can collide on the shared LoRa channel; CRC rejects
corrupted packets, but there is no proven collision avoidance or radio retry
for STATUS. Stagger node power-on for controlled testing and watch each
device's heartbeat. EM1 challenges and commands use the Bridge's single
serialized transmitter, while independently scheduled nodes may still
occasionally overlap on the air. Radio timing with five nodes requires a
separate physical validation before operational deployment.
