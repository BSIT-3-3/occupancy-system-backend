# Administrator notifications

The backend stores notifications for events that need an administrator's attention. Each notification is saved in the same database transaction as its source event, so a failed event does not leave a misleading alert. The desktop application is outside this repository and must retrieve these records itself.

## Events

| Type | Created when |
| --- | --- |
| `OCCUPANCY_CHANGED` | A direct or Gateway occupancy event changes a room between `AVAILABLE` and `OCCUPIED`. |
| `ASSISTANCE_REQUESTED` | An authenticated Room Node creates a Need Assistance request. |
| `EMERGENCY_BROADCAST` | An administrator confirms and creates a broadcast. |
| `GATEWAY_COMMAND_FAILED` | The Gateway first reports a broadcast target as `FAILED`. |
| `DEVICE_ONLINE` | A registered device first communicates after being non-online. |
| `DEVICE_OFFLINE` | Heartbeat timeout reconciliation changes an online device to offline. |

Repeated Gateway occupancy messages, unchanged room status, repeated online heartbeats, and repeated failure reports do not create another notification. Each notification also has a unique source-event key in the database.

## Desktop polling

`GET /api/notifications` requires an active administrator Bearer token. It returns the newest notifications first, up to 50 by default. `limit` can be 1 through 100.

To receive new notifications, pass the previous `next_cursor` as `after_id`. The response then returns newer records in ascending ID order, so a busy period with more notifications than one page can be drained without skipping records. Save the returned cursor only after the client has handled the page. An empty page retains the supplied cursor.

```json
{
  "items": [
    {
      "notification_id": 42,
      "notification_type": "ASSISTANCE_REQUESTED",
      "source_type": "assistance_request",
      "source_id": 17,
      "room_id": 5,
      "message": "Assistance requested in room 101",
      "created_at": "2026-12-01T02:30:00"
    }
  ],
  "next_cursor": 42
}
```

An initial call supplies recent history. The desktop can then poll with its returned cursor. It should use the source type and ID to open the appropriate existing detail or history view. The polling interval is a desktop choice; no push service or new notification channel is required.

The backend does not track read/unread status. A shared versus per-administrator read state has not been specified. Gateway connection faults that are never reported to the backend cannot generate a backend notification; reported broadcast failures and device heartbeat timeouts can.
