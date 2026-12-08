# Gateway authentication and node heartbeat

Register each node through the administrator device API with its `device_id`, `device_code`, and assigned `room_id`. An administrator can change `registration_status` to `PENDING` or `DEACTIVATED` to stop reports, then back to `REGISTERED` to reactivate. Device IDs and room assignments remain in the database.

Every registered device has an individual key. The backend reads `DEVICE_API_KEY_HASHES` from environment configuration as a JSON object mapping device IDs to SHA-256 hex digests. The Gateway Bridge selects the matching plaintext key from its room-to-device configuration. Requests send `X-Device-Key`; the backend hashes it and compares it in constant time, then checks registration, active-room state, and any supplied room ID. Missing or invalid keys return 401, while an unregistered device or invalid room association is rejected with 403. Admin and WinForms authentication continues to use JWTs. Rotating or revoking a device key means replacing/removing its hash from backend configuration and updating/restarting the bridge configuration.

The backend contains a serial bridge for assistance and occupancy frames. ESP32/LoRa firmware is not part of this repository. Configure each node to send its stable `device_id`, event type, and occupancy status to the Gateway; no backend API credential belongs on the node. The Gateway must preserve that identity when forwarding. See [Gateway communication](gateway-communication.md) for the frame and HTTP contracts.

Run `flask --app server reconcile-device-status` on a schedule if the desktop needs timely OFFLINE state. Set `DEVICE_HEARTBEAT_TIMEOUT_SECONDS` to match the node reporting interval plus expected radio and network delays.
