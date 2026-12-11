# Room Occupancy Monitoring backend

## Local setup

1. Create a PostgreSQL database and Python virtual environment, then install `requirements.txt`.
2. Copy `.env.example` to `.env`. Set the PostgreSQL values, a random `JWT_SECRET_KEY` of at least 32 characters, and `DEVICE_API_KEY_HASHES` as a JSON object mapping each registered device ID to the SHA-256 hex digest of its key. Do not commit `.env`.
3. Run `flask --app server db upgrade`. This applies the migration that removes `room_device.credential_hash`; it keeps room, device, and occupancy records. Back up a populated database first because existing per-device hashes are discarded. The migration follows the assistance soft-delete revision in this checkout.
4. Run `flask --app server create-admin`, then start the REST and Socket.IO server with `python server.py`.
5. Register rooms and nodes through the administrator APIs. Each node needs a stable `device_id` and room assignment. Add the node's SHA-256 key digest to backend `DEVICE_API_KEY_HASHES` and its raw key to the Gateway Bridge environment as `DEVICE_KEY_<ROOM_IDENTIFIER>`.
6. Set `BACKEND_URL` and serial settings as needed, then run `python api/gateway/bridge.py` after the Flask server is running.

The Gateway Bridge forwards device-originated operations with the corresponding `X-Device-Key`; each key authenticates only its registered device. See [Gateway communication](docs/gateway-communication.md). Admin and WinForms requests continue to use JWT authentication.

For administrator login, refresh rotation, logout, response fields, and the expired-access-token logout limitation, see [Authentication session contract](docs/authentication-session.md).

For device OFFLINE tracking, schedule `flask --app server reconcile-device-status` and configure `DEVICE_HEARTBEAT_TIMEOUT_SECONDS`. The backend uses no device-key database column; rotate/revoke a key by updating both environment configurations and restarting the affected processes.

Socket.IO connections require an administrator access token in the connection auth payload. Set `SOCKETIO_ALLOWED_ORIGINS` to a comma-separated allowlist of exact origins when clients send an `Origin` header; the default allows same-origin browser clients. Do not set a wildcard. `SOCKETIO_AUTH_CHECK_INTERVAL` optionally controls how often active connections are rechecked for token expiry, session revocation, or account deactivation (default: 15 seconds). Native clients that omit `Origin` are still authenticated by their JWT.
