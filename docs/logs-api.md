# Activity logs

The backend stores four kinds of administrator-visible activity in `activity_log`:

- `EVENT`: occupancy events, assistance requests, device ONLINE/OFFLINE changes, and emergency broadcast creation.
- `COMMUNICATION`: accepted Gateway occupancy messages, broadcast dispatch/failure/acknowledgment, and rejected Gateway requests.
- `AUDIT`: successful administrator changes to accounts, rooms, devices, roles, profiles, assistance, occupancy history, and broadcasts; successful authentication actions, rejected logins, and CLI administrator bootstrap/device-key rotation.
- `SYSTEM`: HTTP requests that returned a 5xx error.

Event and accepted communication records are written in the same transaction as their source change. Retries that do not make another change do not add another such record. Audit, rejected communication, and system error records are written after the HTTP operation. If that separate write fails, the Flask logger records the failure; a database outage cannot produce a database log.

The logs store event type, creation time, actor and resource IDs where available, room/device IDs, and a small controlled details object. They do not copy request bodies, passwords, tokens, device credentials, or raw exception messages. The existing occupancy, device status, and emergency target tables remain the detailed source records.

## Administrator API

`GET /api/logs/events`, `/api/logs/system`, `/api/logs/communication`, and `/api/logs/audit` require an active administrator Bearer token. Each returns `{"items": [...], "next_cursor": <oldest returned log ID or null>}` with newest records first. Pass `before_id=<next_cursor>` to fetch older records. `limit` defaults to 50 and may be 1 through 100. Optional exact-match filters are `event_type`, `room_id`, `device_id`, and `actor_id`.

`GET /api/logs/{category}/{log_id}` retrieves one record in that category. Unknown categories or IDs return 404. Query validation errors return 400; missing or non-admin credentials return 401 or 403.

No Gateway radio-layer traffic is directly visible to this backend. It can log only HTTP messages and delivery reports that reach it. Routine successful heartbeat polling is represented by device status transitions rather than one log per heartbeat.
