# DEV-PROV-03.2 — dynamic development simulator

Dynamic mode requires `EM1_DEV_SIMULATION_ENABLED=1`,
`EM1_DEV_DYNAMIC_ENABLED=1`, `EM1_DEV_DATABASE_NAME` equal to `DB_NAME`,
`DEVICE_PROVISIONING_API_ENABLED=1`,
`DEVICE_DYNAMIC_CREDENTIALS_ENABLED=1`, and a private
`DEVICE_PROVISIONING_SECRET_DIR`. It requires migration `f4e8c2a19b67` and
keeps Flask TESTING off. This configuration is enabled for the local development
database.

`server.py` validates the configured database identity and migration before
creating a private `.simulator/em1-dynamic-agent.json` pairing file. The
loopback simulator agent uses a random 256-bit token in that file. The backend
health endpoint exposes only its hash. Discovery and challenge routes require
both loopback origin and the agent token. Discovery returns non-secret routing
and private enrollment references; raw HTTP and radio keys are never returned
over HTTP. `node_simulator.py` reads the shared private development store
locally. It passes only active HTTP keys and routing to `EmergencyBridge`; raw
radio keys go only to `SimulatedNode` and the backend key provider.

After an administrator records configuration issuance, the simulator discovers
the pending enrollment, installs its staged key, obtains bounded HTTP and
RADIO challenges as the authenticated agent, and submits the node's HMAC
proofs. The administrator still decides when to activate the verified device.
The Bridge only polls active devices. Adding a node does not restart existing
workers. Rotation installs the new radio key alongside historical keys while
the old HTTP key remains active until verified activation.

The state marker binds the directory to the database identity, while each
node file is named by a hash of its device ID and validates its stored identity
and radio address on restart. A manifest-wide hash no longer invalidates
existing state when another device is added. Boot epoch, command deduplication,
STOP tombstones, active alert, and pending reports remain in the node file.
There is no fixed five-node provisioning limit. Discovery, runtime, Gateway,
and Bridge validate distinct identities and backend pairing. Practical shared
radio capacity requires hardware verification.

The isolated test harness remains available for regression testing. The
previous static manifest mode has been removed. Dynamic mode does not use physical serial
transport and does not enable operational EM1 publication.

For the existing local `dbrooms` development database, run
`python tools/enable_dynamic_development.py` once after migration. The command
checks the database identity and revision, then appends only non-secret flags
to the existing `.env`. It does not provision devices. Daily startup is
`python server.py`, then `python node_simulator.py`, then the existing desktop
application. The simulator may initially discover zero active nodes. A new
simulated device is discovered after administrator provisioning, configuration
issuance, simulator proof, and activation through Device Management. Existing
The reviewed LEGACY test records were deleted after a restore-verified backup.
DEV001/DEV002 can now enter dynamic provisioning; they still require
authenticated verification and activation before EM1 publication.
