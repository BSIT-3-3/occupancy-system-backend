# Gateway communication in this backend

The Gateway uses the existing per-Room-Node `X-Device-Key` over HTTP(S). The
backend authenticates the device identified in each request. `gateway_id` in
an occupancy message is descriptive; there is no separate Gateway credential
or Gateway health record in the current schema.

## Room Node data sent by the Gateway

- `POST /api/gateway/messages` accepts a forwarded occupancy event with
  `gateway_id`, `device_id`, `event_type`, `occupancy_status`, and a timezone-aware
  ISO 8601 `timestamp`. The backend validates all fields, authenticates the
  device, and checks its assigned active room. It stores the event, updates the
  room's current occupancy, and refreshes device communication status.
- Repeating the exact same device, event type, status, and timestamp returns
  HTTP 200 with the original event. A new event older than or equal to the
  room's current occupancy update returns HTTP 409 and does not change the
  room. A newly stored event returns HTTP 201.
- `POST /api/gateway/devices/{device_id}/heartbeat` accepts an empty body and
  the matching device key. It updates the device's last communication time and
  ONLINE status through the existing heartbeat service.

The dashboard reads room occupancy and device connectivity from these stored
records. The existing `reconcile-device-status` CLI must run on a schedule to
mark devices OFFLINE after the configured heartbeat timeout. Receiving an
occupancy event refreshes device communication, but it does not replace a
regular heartbeat schedule.

## Commands retrieved by the Gateway

The backend does not push LoRa frames. For each provisioned device, the Gateway
polls `GET /api/gateway/devices/{device_id}/emergency-broadcasts/pending` with
that device's key. The response contains only pending broadcasts for its room
and includes the message, room ID, device ID, broadcast ID, and target ID.
After transmission, the Gateway posts to that device's `/dispatch` route.
On radio or network failure it posts a `FAILED` result with a reason to the
`/result` route. A Room Node receipt is sent to the broadcast
`/acknowledgments` route. All command operations reject an inactive room or
invalid device key.

The Gateway firmware, LoRa protocol, retry policy, Gateway identity, and a
separate Gateway ONLINE/OFFLINE signal remain outside this backend. Gateway
health cannot be inferred reliably from Room Node heartbeats alone.
