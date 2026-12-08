# Gateway communication

Room Nodes send their identity and occupancy data over LoRa to the Gateway. The Gateway Bridge maps each received room identifier to a device ID and that node's individual key. It forwards HTTP(S) requests with `X-Device-Key`; there is no shared Gateway API key. Configure each raw key only on the bridge, and configure the matching SHA-256 digest in backend `DEVICE_API_KEY_HASHES`. Do not commit or log either value. Use HTTPS outside local development.

The backend uses each reported `device_id` to find its `room_device` record and assigned room. The device must be `REGISTERED`, and its room must be active. Device and room records remain necessary for occupancy history, heartbeat status, emergency broadcasts, and the desktop dashboard. The `gateway_id` field is descriptive; authorization is based on the individual device key.

## Occupancy

`POST /api/gateway/messages` accepts `gateway_id`, `device_id`, `event_type`, `occupancy_status` (`AVAILABLE` or `OCCUPIED`), and a timezone-aware ISO 8601 `timestamp`, authenticated with the corresponding `X-Device-Key`. The backend derives the room from the registered device and rejects credentials that do not match the body `device_id`. It saves the event, updates room occupancy and device communication status, and creates the existing logs and notifications. An exact retry returns 200 with the original event; a new event returns 201; a stale event returns 409. Missing or invalid device credentials return 401.

The repository's serial bridge (`api/gateway/bridge.py`) accepts `RX|STATUS|<room_identifier>|<occupancy>|<assistance>|<emergency>` frames. It maps the room identifier to a registered device and selects that device's configured key for occupancy and assistance requests. The emergency flag in this frame is not currently forwarded. The serial source must preserve the correct room/device identity; radio sender verification and firmware are outside this repository.

## Heartbeats and emergency commands

`POST /api/gateway/devices/{device_id}/heartbeat` accepts an empty body. `POST /api/device-monitoring/heartbeat` accepts JSON `{"device_id": "DEV001"}`. Both require that device's `X-Device-Key`. An event refreshes the device's communication time; `flask --app server reconcile-device-status` still marks timed-out devices offline and needs a scheduler.

The Gateway may poll `GET /api/gateway/devices/{device_id}/emergency-broadcasts/pending`, report `/dispatch` or `/result`, and post `/api/gateway/emergency-broadcasts/{broadcast_id}/acknowledgments` using the targeted device's `X-Device-Key`. The key is matched to the path or body device ID and the operation remains scoped to that device's assigned room. These contracts do not use a shared Gateway credential. The Gateway firmware, LoRa retry policy, and hardware health signal are outside this repository.
