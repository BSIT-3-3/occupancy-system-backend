# School installation acceptance checklist

Record the date, operator, device IDs, and actual result for each item. Software checks do not prove physical radio operation.

## Software and Desktop

- [ ] Apply Update verifies checksums, saves the previous backend files, Desktop executable, and launchers, and creates **Start System** and **Stop System** shortcuts. The visible Start System points to the existing supervised test launcher; the status-only `launchers\Start System.bat` remains available by file path.
- [ ] The status-only fallback starts PostgreSQL when needed, starts the backend on loopback port 5000, detects or offers the Gateway COM port, and opens the Desktop. It does not enable physical EM1 transmission.
- [ ] Existing administrator signs in. Existing accounts, profiles, roles, and password hashes are retained.
- [ ] Create a room in Room Management; register a physical Room Node for it in Device Management.
- [ ] With the Room Node connected by USB to the backend computer, complete Desktop setup, radio and HTTP possession verification, and activation. Activation must not succeed before verification.
- [ ] Gateway loads the activated node from its private manifest without hand-editing credentials or restarting the backend. A missing Gateway must be shown clearly rather than as an ONLINE node.
- [ ] Audit Logging shows provisioning and activation actions; unchanged six-second Gateway presence reports do not accumulate repeated audit rows.
- [ ] Stop System refuses shutdown if an emergency reservation or command remains unresolved; otherwise it closes launcher-owned components only.
- [ ] After a computer restart, the status-only fallback restores monitoring without duplicate backend, Gateway, or Desktop instances. The visible Start System still requires supervised confirmation.

## Physical Room Node and Gateway — observe on the actual hardware

- [ ] Gateway firmware, USB COM port, antenna, and power are checked. Gateway console reports connected and routes the enrolled node.
- [ ] Actual LoRa STATUS from each node reaches the Gateway, and its first authenticated heartbeat makes it ONLINE. Disconnect a node beyond the configured timeout and confirm OFFLINE; reconnect and confirm ONLINE.
- [ ] Occupancy changes on the node appear in the Desktop and do not create a new occupancy event for every unchanged STATUS packet.
- [ ] The physical assistance button creates an assistance request and Desktop notification. The button never terminates an emergency.
- [ ] Test multiple nodes independently; verify that one offline node does not prevent another node's telemetry.
- [ ] Use the visible Start System for supervised EM1 testing only after an authorized person confirms antennas, alarm area, physical Gateway `TX_READY`, and emergency readiness. Verify authenticated ALERT receipt, Resolve/Cancel STOP delivery, automatic STOP ACK, and reservation release for each node. If any termination is unconfirmed, leave the system running and do not claim success.

## Evidence and sign-off

- [ ] Keep installation logs, migration revision, protected backup location, and test results with the project record. Do not include raw credentials in public submission material.
- [ ] Record any unresolved hardware issue separately from passed software tests. No physical emergency capability is claimed unless it was actually observed.
