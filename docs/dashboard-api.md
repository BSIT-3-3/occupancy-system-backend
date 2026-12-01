# Dashboard data contract

`GET /api/dashboard/summary` requires an active administrator bearer token.
It reads current database state on each request and returns:

- `rooms`: every room with its current `occupancy_status`,
  `last_occupancy_update`, `is_active`, and assigned device information.
- `room_counts`: total, active, available, occupied, unknown, and inactive
  room counts. Availability and occupancy counts include active rooms only.
- `assistance_counts`: pending, acknowledged, and their active total.
- `active_emergency_count`: broadcasts with at least one target still pending
  or dispatched. This describes delivery progress; the system has no separate
  emergency-resolved state.
- `emergency_alerts`: up to ten most recent broadcasts still in delivery,
  including their targeted rooms and delivery statuses.
- `device_counts`: the existing registered/online/offline/unknown Room Node
  connectivity summary.
- `generated_at`: the time the snapshot was assembled.

An empty system returns `rooms: []`, `emergency_alerts: []`, and zero counts.
Database failures return HTTP 500 with a generic error message. The desktop
should show a loading state while fetching, an empty-room message when the
rooms array is empty, and a retryable error state for non-200 responses.
Refresh the endpoint when the dashboard opens and after relevant actions; use
periodic polling if the desktop needs near-real-time changes. The backend
does not push dashboard updates, and this read does not run offline-device
reconciliation.

Gateway health is not represented in the current database. Room Node heartbeat
status can indicate loss of communication through a Gateway, but it cannot
prove whether the Gateway itself is online. A separate Gateway status source
is needed before the desktop can display Gateway health accurately.
