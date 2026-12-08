# Room Occupancy Monitoring backend

## Local setup

1. Create a PostgreSQL database and Python virtual environment, then install `requirements.txt`.
2. Copy `.env.example` to `.env`. Set the PostgreSQL values, a random `JWT_SECRET_KEY` of at least 32 characters, and a separate random `GATEWAY_API_KEY`. Do not commit `.env`.
3. Run `flask --app server db upgrade`. This applies the migration that removes `room_device.credential_hash`; it keeps room, device, and occupancy records. Back up a populated database first because existing per-device hashes are discarded. The migration follows the assistance soft-delete revision in this checkout.
4. Run `flask --app server create-admin`, then `flask --app server run`.
5. Register rooms and nodes through the administrator APIs. Each node needs a stable `device_id` and room assignment, but no API key. New node records are registered automatically.
6. Configure the Gateway or serial bridge with the same `GATEWAY_API_KEY`. Set `BACKEND_URL`, `GATEWAY_ID`, and serial settings if using `api/gateway/bridge.py`. Run the bridge with `python api/gateway/bridge.py` after the Flask server is running.

The Gateway sends occupancy events to `POST /api/gateway/messages` with `X-Gateway-Key`. Multiple nodes use that same header; their `device_id` values identify the rooms. See [Gateway communication](docs/gateway-communication.md). Admin and WinForms requests continue to use JWT authentication.

For device OFFLINE tracking, schedule `flask --app server reconcile-device-status` and configure `DEVICE_HEARTBEAT_TIMEOUT_SECONDS`. No `rotate-device-key` step or node credential configuration is needed.
