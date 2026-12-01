# Backend Implementation Status

## Implementation summary

This is a source review of the supplied checklist, updated after the authentication and startup fixes. `create_app()` now returns the Flask app, and blueprints are registered once in `api/__init__.py`. The test suite passes. Statuses still mark routes as **Partially Implemented** where their paths or behavior differ from the supplied contract. Many management routes use `/rooms` or `/devices`, rather than the required `/api/...` paths.

The code has database backed room/device management, admin JWT sessions, device key checks, heartbeats, occupancy event handling, assistance workflows, emergency broadcast records, dashboard summaries, administrator notifications, and activity logs. The report module is largely absent.

## Authentication and accounts

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| POST `/api/auth/login` | Implemented | Validates active ADMIN credentials and creates a database backed access/refresh session. `api/authentication/routes.py`, `services/authentication/auth.py`, `services/authentication/tokens.py` |
| Administrator authorization | Implemented | `admin_required` checks active ADMIN accounts on protected management and history routes; device generated writes use device keys. `api/security.py`, `api/assistance/routes.py`, `api/occupancy/routes.py` |
| Password hashing | Implemented | Admin creation and account updates hash passwords; login verifies hashes. `cli.py`, `services/authentication/user.py`, `services/authentication/auth.py` |
| Gateway/device authentication | Partially Implemented | Per-device keys protect device and forwarded gateway requests; a separate Gateway identity/credential is still undecided. `services/security/device_auth.py`, `api/gateway/routes.py`, `api/assistance/routes.py` |
| POST `/api/auth/logout` (optional) | Implemented | Revokes the current database session and its access/refresh tokens. `api/authentication/routes.py`, `services/authentication/tokens.py`, `api/security.py` |
| User account management (clarify) | Needs Clarification | Admin protected `/users` CRUD manages ADMIN accounts; public `/api/auth/register` now creates USER accounts that cannot admin-login. The requirement still does not decide whether admins should manage additional account types. `api/users/routes.py`, `services/authentication/user.py`, `api/authentication/routes.py` |

## Rooms

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| GET `/api/rooms` | Implemented | Admin-protected list; legacy `/rooms` alias remains. `api/room_management/routes.py`, `services/room/room.py` |
| GET `/api/rooms/{id}` | Implemented | Admin-protected room detail includes current occupancy and assigned-device status; legacy `/rooms/{id}` alias remains. `api/room_management/routes.py`, `database/models/room.py` |
| POST `/api/rooms` | Implemented | Validated admin-protected creation, unique room number, and initial AVAILABLE state; legacy `/rooms` alias remains. `api/room_management/routes.py`, `services/room/room.py` |
| PUT/PATCH `/api/rooms/{id}` | Implemented | Validated admin-protected replacement and partial updates; deactivation also deactivates the assigned device. Legacy aliases remain. `api/room_management/routes.py`, `services/room/room.py` |
| DELETE `/api/rooms/{id}` | Implemented | Soft-deactivates the room and assigned device while preserving room, occupancy, and assistance history. Legacy alias remains. `api/room_management/routes.py`, `services/room/room.py` |
| PATCH `/api/rooms/{id}/status` | Implemented | Admin-protected `is_active` update; deactivation reuses the room service lifecycle behavior. `api/room_management/routes.py`, `services/room/room.py` |
| PUT `/api/rooms/{id}/device` | Implemented | Admin-protected assignment/reassignment of an existing device; reuses device service checks for active rooms and one-device-per-room. `api/room_management/routes.py`, `services/device/device.py`, `database/models/room_device.py` |

## Devices

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| GET `/api/devices` | Partially Implemented | Database backed list exists at `/devices`; required path differs. `api/device_management/routes.py`, `services/device/device.py` |
| GET `/api/devices/{id}` | Partially Implemented | `/devices/{id}` returns registration details; communication status is separate at `/api/device-monitoring/devices/{id}/status`. `api/device_management/routes.py`, `api/device_monitoring/routes.py` |
| POST `/api/devices` | Partially Implemented | `/devices` validates unique ID/code and room assignment; devices start PENDING and require CLI key provisioning. `api/device_management/routes.py`, `services/device/device.py`, `cli.py` |
| POST `/api/devices/status` | Partially Implemented | Authenticated heartbeat updates communication state at `/api/device-monitoring/heartbeat`; required gateway path and message contract differ. Offline reconciliation requires an external schedule. `api/device_monitoring/routes.py`, `services/device/heartbeat.py`, `services/device/monitoring.py` |
| PATCH `/api/devices/{id}` (clarify) | Needs Clarification | `/devices/{id}` edits code, name, room, and limited registration status, but permitted configuration fields remain unspecified. `api/device_management/routes.py`, `services/device/device.py` |
| Device activation/deactivation (clarify) | Needs Clarification | Deactivation exists through `/devices/{id}` or DELETE; activation requires the `rotate-device-key --activate` CLI. Desired API control is unspecified. `api/device_management/routes.py`, `services/security/device_keys.py`, `cli.py` |
| Firmware version tracking (optional) | Not Implemented | No firmware field in the device model or management API. `database/models/room_device.py`, `api/device_management/routes.py` |

## Occupancy

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| POST `/api/occupancy/events` | Implemented | Validates device key, room assignment, and status, then stores event and updates room. `api/occupancy/routes.py`, `services/occupancy/events.py`, `database/models/occupancy_event.py` |
| GET `/api/occupancy/events` | Implemented | Admin protected event history query supports a limit; room filtering remains a separate checklist item. `api/occupancy/routes.py` |
| GET `/api/rooms/{id}/occupancy` (or room details) | Partially Implemented | Current status is stored and returned by `/rooms/{id}`; required `/api/rooms` path differs. `database/models/room.py`, `api/room_management/routes.py` |
| GET `/api/rooms/{id}/occupancy/history` (or filtered events) | Not Implemented | No room history route or room filter on the general event list. `api/occupancy/routes.py` |

## Assistance

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| POST `/api/assistance/requests` | Partially Implemented | Authenticated `/assistance-requests` stores PENDING requests and checks room/device association; required path differs. `api/assistance/routes.py`, `database/models/assistance_request.py` |
| GET `/api/assistance/requests` | Partially Implemented | Admin protected `/assistance-requests` lists history, but has no active filter and uses a different path. `api/assistance/routes.py` |
| GET `/api/assistance/requests/{id}` | Partially Implemented | Admin protected detail lookup exists at `/assistance-requests/{id}`; required path differs. `api/assistance/routes.py` |
| PATCH `/api/assistance/requests/{id}/acknowledge` | Partially Implemented | PENDING to ACKNOWLEDGED transition and timestamp exist through admin protected PUT `/assistance-requests/{id}`; required route is absent. `api/assistance/routes.py` |
| PATCH `/api/assistance/requests/{id}/resolve` (clarify) | Needs Clarification | ACKNOWLEDGED to RESOLVED exists through PUT, but whether resolution is required and its API contract are undecided. `api/assistance/routes.py` |

## Emergencies and gateway commands

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| POST `/api/emergencies` | Implemented | Admin protected; requires explicit confirmation and accepts selected room and device IDs. Also available at `/api/admin/emergency-broadcasts`. `api/emergency_notification/routes.py`, `services/emergency_notification/broadcast.py` |
| GET `/api/emergencies` | Implemented | Admin protected broadcast history with target status. `api/emergency_notification/routes.py` |
| GET `/api/emergencies/{id}` | Implemented | Admin protected broadcast detail and per-room delivery/failure state. `api/emergency_notification/routes.py` |
| POST `/api/emergencies/{id}/acknowledgments` (clarify) | Needs Clarification | Provisional device authenticated gateway acknowledgment exists at `/api/gateway/emergency-broadcasts/{id}/acknowledgments`; sender/meaning and required path await decision. `api/emergency_notification/routes.py`, `docs/proposed-gateway-broadcast-contract.md` |
| PATCH `/api/emergencies/{id}/cancel` | Not Implemented | No cancellation route or canceled state. `api/emergency_notification/routes.py`, `database/models/emergency_broadcast.py` |
| Gateway pending commands | Implemented | Per-device authenticated pending feed at `/api/gateway/devices/{device_id}/emergency-broadcasts/pending`. `api/emergency_notification/routes.py` |
| Gateway dispatch and failure result | Implemented | Per-device authenticated dispatch and failure-result routes update only the target room. `api/emergency_notification/routes.py`, `services/emergency_notification/broadcast.py` |

## Gateway communication

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| Receive occupancy messages | Implemented | `/api/gateway/messages` validates the device key and payload, processes exact retries once, rejects stale room updates, and refreshes device communication status. `api/gateway/routes.py`, `services/gateway/messages.py` |
| Receive assistance messages | Partially Implemented | Authenticated `/assistance-requests` accepts forwarded device requests, but the gateway message endpoint has no assistance message type. `api/gateway/routes.py`, `api/assistance/routes.py` |
| Receive device status messages | Implemented for Room Nodes | Authenticated `POST /api/gateway/devices/{device_id}/heartbeat` reuses the existing heartbeat service and offline reconciliation. Separate Gateway health is not modeled. `api/gateway/routes.py`, `services/device/heartbeat.py` |
| Send emergency commands | Implemented as polling | Authenticated per-device pending feed, dispatch, failure-result, and acknowledgment routes are available. Gateway firmware must poll and transmit over LoRa. `api/emergency_notification/routes.py` |
| Incoming message validation | Implemented for occupancy | Required fields, types, lengths, status, timezone-aware timestamp, and unsupported fields are checked. `gateway_id` is descriptive, not authenticated. `api/gateway/routes.py` |
| Communication error handling | Partially Implemented | Database failures return safe errors; Gateway command failures can be reported per target. No persistent Gateway connection or LoRa failure log exists. `api/gateway/routes.py`, `api/emergency_notification/routes.py` |
| Message acknowledgment (clarify) | Needs Clarification | HTTP success responses and emergency receipt acknowledgment exist; the general message acknowledgment contract is undefined. `api/gateway/routes.py`, `api/emergency_notification/routes.py` |
| Retry mechanism (clarify) | Needs Clarification | No backend retry workflow; retry ownership and rules are unspecified. `docs/device-authentication-and-heartbeat.md`, `docs/proposed-gateway-broadcast-contract.md` |

## Dashboard

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| GET `/api/dashboard/summary` | Implemented | Admin-protected current snapshot of rooms, counts, assistance, emergency delivery, and device connectivity. `api/dashboard/routes.py`, `services/dashboard/summary.py` |
| Total room count | Implemented | Counts all room records; inactive rooms are counted separately. `services/dashboard/summary.py` |
| Available room count | Implemented | Counts active rooms with current AVAILABLE occupancy. `services/dashboard/summary.py` |
| Occupied room count | Implemented | Counts active rooms with current OCCUPIED occupancy. `services/dashboard/summary.py` |
| Active assistance count | Implemented | Counts PENDING and ACKNOWLEDGED requests. `services/dashboard/summary.py` |
| Active emergency count | Implemented for delivery | Counts broadcasts with at least one PENDING or DISPATCHED target; emergency resolution is not modeled. `services/dashboard/summary.py` |
| Online device count | Partially Implemented | Query exists in device monitoring summary; offline timeout depends on scheduled CLI reconciliation. `services/device/monitoring.py`, `api/device_monitoring/routes.py`, `cli.py` |
| Offline device count | Partially Implemented | Same summary query and scheduling limitation. `services/device/monitoring.py`, `api/device_monitoring/routes.py`, `cli.py` |

## Notifications

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| GET `/api/notifications` | Implemented | Admin-protected recent history and `after_id` cursor polling with validated `limit`. `api/notifications/routes.py`, `database/models/notification.py` |
| Occupancy notifications | Implemented | Direct and Gateway occupancy writes notify administrators when a room's status changes. `services/occupancy/events.py`, `services/gateway/messages.py` |
| Assistance notifications | Implemented | A new Room Node assistance request creates a notification in the same transaction. `api/assistance/routes.py` |
| Emergency notifications | Implemented | Broadcast creation and first reported delivery failure create notifications. `services/emergency_notification/broadcast.py` |
| Device notifications | Implemented | ONLINE/OFFLINE transitions create notifications; repeated heartbeats do not. `services/device/heartbeat.py`, `services/device/monitoring.py`, `services/gateway/messages.py` |
| Timely notification delivery | Implemented as polling | The desktop can poll `GET /api/notifications?after_id=...`; client UI is outside this repository. `api/notifications/routes.py` |
| Read/unread notification management (clarify) | Needs Clarification | Whether read state is shared or per administrator is undecided; cursor polling supports delivery without read state. `database/models/notification.py` |

## Logs

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| GET `/api/logs/events` | Implemented | Admin-protected event log for occupancy, assistance, device transitions, and emergency creation. `api/logs/routes.py`, `database/models/activity_log.py` |
| GET `/api/logs/system` | Implemented | Admin-protected persisted HTTP 5xx history when the database can accept the record. `services/activity_log/request_logging.py` |
| GET `/api/logs/communication` | Implemented | Accepted Gateway occupancy messages, broadcast dispatch/failure/acknowledgment, and rejected gateway requests are logged without credentials or raw payloads. `services/gateway/messages.py`, `services/emergency_notification/broadcast.py`, `services/activity_log/request_logging.py` |
| GET `/api/logs/audit` | Implemented | Successful authentication/account/admin mutations and rejected login attempts are recorded with actor and resource IDs where available. `services/activity_log/request_logging.py` |
| Automatic event logging | Implemented | Core event logs share their source transaction and use unique source keys to avoid retry duplicates. `services/occupancy/events.py`, `services/device/heartbeat.py`, `services/device/monitoring.py` |
| Automatic audit logging | Implemented, best effort | Request-level audit records are committed after a successful operation; a logging write failure is reported to the Flask logger. `services/activity_log/request_logging.py` |
| Automatic error logging | Implemented, best effort | HTTP 5xx responses create sanitized system logs when database writes are available; database outages still rely on the Flask logger. `services/activity_log/request_logging.py` |

## Reports and health

| Endpoint / Feature | Status | Remarks |
| ------------------ | ------ | ------- |
| GET `/api/reports/occupancy` | Not Implemented | No room/daily/monthly reporting query or route. `api/occupancy/routes.py` |
| GET `/api/reports/utilization` | Not Implemented | No utilization query or route. `api/` |
| GET `/api/reports/assistance` | Not Implemented | No response report query or route. `api/assistance/routes.py` |
| GET `/api/reports/emergencies` | Not Implemented | No emergency report route. `api/emergency_notification/routes.py` |
| GET `/api/reports/notifications` | Not Implemented | No notification store or report route. `database/models/`, `api/` |
| GET `/api/reports/devices` | Not Implemented | Status history exists but no device report route. `api/device_monitoring/routes.py` |
| GET `/api/reports/events` | Not Implemented | No system event report route. `api/` |
| GET `/api/reports/audit` | Not Implemented | No audit records or report route. `database/models/`, `api/` |
| Report export (clarify) | Needs Clarification | Format and export responsibility are undecided; no export code. `api/` |
| GET `/api/health` (optional) | Partially Implemented | A simple `/health` response exists, but the required optional path differs. `api/general/routes.py` |
| GET `/api/health/database` | Not Implemented | No connectivity check route. `api/general/routes.py` |

## Recommended development priorities

1. Align remaining required `/api/...` paths and settle whether the Gateway needs its own identity beyond per-device keys.
2. Complete gateway assistance message routing and add emergency command delivery/results.
3. Add emergency history/detail/cancellation and the required dashboard aggregates.
4. Build reports from the existing event, communication, system, and audit records.
5. Resolve checklist items marked for clarification, then add optional firmware, export, and health routes if selected.
