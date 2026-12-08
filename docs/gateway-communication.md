# Gateway communication

Room Nodes send their identity and occupancy data over LoRa to the Gateway. Nodes do not need backend credentials. The Gateway sends HTTP(S) requests with one `X-Gateway-Key` header, whose value matches `GATEWAY_API_KEY` on the Flask backend. Keep this secret out of firmware, source control, URLs, and logs. Use HTTPS outside local development.

The backend uses each reported `device_id` to find its `room_device` record and assigned room. The device must be `REGISTERED`, and its room must be active. Device and room records remain necessary for occupancy history, heartbeat status, emergency broadcasts, and the desktop dashboard. The `gateway_id` field in occupancy messages is descriptive; there is one configured Gateway credential, not a credential database.

## Occupancy

`POST /api/gateway/messages` with `X-Gateway-Key` accepts `gateway_id`, `device_id`, `event_type`, `occupancy_status` (`AVAILABLE` or `OCCUPIED`), and a timezone-aware ISO 8601 `timestamp`. The backend derives `room_id` from the registered device. It saves the event, updates the room occupancy and device communication status, and creates the existing logs and notifications. An exact retry returns 200 with the original event; a new event returns 201; a stale event returns 409. Missing or incorrect Gateway credentials return 401. A missing server key returns 503 and fails closed.

The repository's serial bridge (`api/gateway/bridge.py`) accepts `RX|OCCUPANCY,<device_id>,<event_type>,<occupancy_status>` and forwards it to this route. It assigns a UTC timestamp at receipt. It also accepts the existing `RX|ASSISTANCE,<device_id>` frame and forwards to `POST /assistance-requests`. The backend derives the assistance room from the device when no `room_id` is supplied. The serial source must provide the correct registered `device_id`; radio sender verification and firmware are outside this repository.

## Heartbeats and emergency commands

`POST /api/gateway/devices/{device_id}/heartbeat` accepts an empty body. `POST /api/device-monitoring/heartbeat` accepts JSON `{"device_id": "DEV001"}`. Both require the Gateway header. An event refreshes the device's communication time; `flask --app server reconcile-device-status` still marks timed-out devices offline and needs a scheduler.

The Gateway may poll `GET /api/gateway/devices/{device_id}/emergency-broadcasts/pending`, report `/dispatch` or `/result`, and post `/api/gateway/emergency-broadcasts/{broadcast_id}/acknowledgments` using the same Gateway header. These operations keep their device and room targeting checks. The Gateway firmware, LoRa retry policy, and hardware health signal are outside this repository.
