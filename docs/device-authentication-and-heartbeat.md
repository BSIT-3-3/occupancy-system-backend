# Gateway authentication and node heartbeat

Individual Room Node credentials have been removed. Register each node through the administrator device API with its `device_id`, `device_code`, and assigned `room_id`. New devices are `REGISTERED`; an administrator can change `registration_status` to `PENDING` or `DEACTIVATED` to stop reports, then back to `REGISTERED` to reactivate. Device IDs and room assignments remain in the database.

The Gateway alone holds `GATEWAY_API_KEY`. It sends that value in `X-Gateway-Key` on occupancy, assistance, heartbeat, and emergency delivery requests. User and WinForms authentication still uses JWTs. Missing or wrong Gateway credentials are rejected before event validation. The backend checks the node registration and room after authenticating the Gateway.

The backend contains a serial bridge for assistance and occupancy frames. ESP32/LoRa firmware is not part of this repository. Configure each node to send its stable `device_id`, event type, and occupancy status to the Gateway; no backend API credential belongs on the node. The Gateway must preserve that identity when forwarding. See [Gateway communication](gateway-communication.md) for the frame and HTTP contracts.

Run `flask --app server reconcile-device-status` on a schedule if the desktop needs timely OFFLINE state. Set `DEVICE_HEARTBEAT_TIMEOUT_SECONDS` to match the node reporting interval plus expected radio and network delays.
