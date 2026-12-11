# Phase 7.8.2 manual integration test guide

Use this guide only with an isolated backend database, two temporary administrator accounts, two temporary active rooms and registered nodes, and synthetic device keys. Do not point the desktop at production, start the serial Gateway Bridge, or connect a physical emergency alarm. The Node Simulator does **not** forward its emergency flag; emergency transitions below are authenticated simulated gateway reports. A `DISPATCHED` report does not prove physical delivery.

## Setup and startup

1. Use a separate test checkout or test-only `.env`; never overwrite an existing deployment `.env`. Follow the backend [README](README.md): install its existing requirements, set `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_NAME` to an isolated PostgreSQL database, and set a test `JWT_SECRET_KEY` of at least 32 characters. Set `DEVICE_API_KEY_HASHES` to a JSON object mapping each registered test `device_id` to the SHA-256 hex digest of its raw test key. Register two active test rooms with identifiers **101** and **102** and nodes **DEV001** and **DEV002** assigned to those rooms. Record their actual numeric room IDs. Create two test administrators with `flask --app server create-admin`. Keep the raw keys and passwords outside source control.
2. In the test backend `.env` set `DEVICE_HEARTBEAT_TIMEOUT_SECONDS=120`, `DEVICE_RECONCILIATION_INTERVAL_SECONDS=30`, and `REALTIME_DIAGNOSTICS=true`, along with the isolated database, JWT, and device key hash values above. In the shell used for the simulator, set the temporary variables below. Its room/device mapping is defined in [`api/gateway/bridge.py`](api/gateway/bridge.py). Do not start that serial bridge.

   ```powershell
   $env:BACKEND_URL = 'http://127.0.0.1:5000'
   $env:DEVICE_KEY_101 = '<raw DEV001 test key>'
   $env:DEVICE_KEY_102 = '<raw DEV002 test key>'
   $env:NODE_SIMULATOR_INTERVAL_SECONDS = '30'
   ```
3. In the isolated backend checkout, run:

   ```powershell
   .\.venv\Scripts\flask.exe --app server db upgrade
   .\.venv\Scripts\flask.exe --app server create-admin
   .\.venv\Scripts\python.exe server.py
   ```

   Run one backend process only, on `127.0.0.1:5000`. `server.py` starts the device reconciliation worker. If using a different virtual environment, substitute its Python and Flask executables. The desktop `Program.cs` points to `http://127.0.0.1:5000/`.
4. In a second shell, with the simulator environment above, run:

   ```powershell
   .\.venv\Scripts\python.exe node_simulator.py
   ```

   Menu **9** starts a node, **1/2** set OCCUPIED/AVAILABLE, **3/4** set REQUESTED/NONE, **7** resends status, **10/11** pause/resume, and **0** exits. Start nodes 101 and 102. The simulator sends device heartbeats with valid frames.
5. Build and run the actual desktop application, then sign in with test administrator A:

   ```powershell
   dotnet build C:\Users\edwar\occupancy-system-desktop\OccupancyMonitor.sln --no-restore
   & 'C:\Users\edwar\occupancy-system-desktop\bin\Debug\OccupancyMonitor.exe'
   ```

   Open the Rooms, Dashboard, Assistance, Device Monitoring, Emergency Control, and Notification Center views during the scenarios. Use test administrator B in a separate login session when checking notification counts.

## Authenticated API requests

The following PowerShell requests use the existing endpoints. Enter isolated test credentials and the actual test room IDs; keep tokens and device keys out of logs. `Invoke-RestMethod` throws on non-2xx responses, so record the HTTP result. Use a new broadcast for each dispatch/acknowledgment/failure sequence.

```powershell
$base = 'http://127.0.0.1:5000'
$testUser = '<test admin username>'
$testPassword = '<test admin password>'
$room101Id = <numeric room ID for 101>
$room102Id = <numeric room ID for 102>
$login = Invoke-RestMethod -Method Post -Uri "$base/api/auth/login" -ContentType 'application/json' -Body (@{username=$testUser; password=$testPassword} | ConvertTo-Json)
$adminHeaders = @{Authorization = "Bearer $($login.access_token)"}
$node101Headers = @{'X-Device-Key' = $env:DEVICE_KEY_101}
$node102Headers = @{'X-Device-Key' = $env:DEVICE_KEY_102}
$body = @{message_text='ISOLATED PHASE 7.8.2 TEST'; confirmed=$true; target_room_ids=@($room101Id,$room102Id)} | ConvertTo-Json
$broadcast = Invoke-RestMethod -Method Post -Uri "$base/api/emergencies" -Headers $adminHeaders -ContentType 'application/json' -Body $body
$broadcastId = $broadcast.broadcast_id
Invoke-RestMethod -Method Get -Uri "$base/api/emergencies/$broadcastId" -Headers $adminHeaders
Invoke-RestMethod -Method Post -Uri "$base/api/gateway/devices/DEV001/emergency-broadcasts/$broadcastId/dispatch" -Headers $node101Headers
Invoke-RestMethod -Method Post -Uri "$base/api/gateway/emergency-broadcasts/$broadcastId/acknowledgments" -Headers $node101Headers -ContentType 'application/json' -Body '{"device_id":"DEV001"}'
Invoke-RestMethod -Method Post -Uri "$base/api/gateway/devices/DEV002/emergency-broadcasts/$broadcastId/result" -Headers $node102Headers -ContentType 'application/json' -Body '{"status":"FAILED","reason":"Isolated simulated gateway report"}'
Invoke-RestMethod -Method Get -Uri "$base/api/emergencies/$broadcastId" -Headers $adminHeaders
```

For independent REST checks, use `GET /api/rooms`, `GET /assistance-requests`, `GET /api/device-monitoring/devices/status`, `GET /api/notifications`, and `GET /api/dashboard/summary` with `$adminHeaders`. The assistance administrator operation is `PUT /assistance-requests/{request_id}` with `{"status":"ACKNOWLEDGED"}` or `{"status":"RESOLVED"}`. Notification read is `POST /api/notifications/{notification_id}/read`; sign in as administrator B and confirm B's unread count is unchanged when A marks a notification read. Use a separate new broadcast if testing different target outcomes.

## Scenarios and expected results

1. **Baseline and navigation.** Sign in; open each module, set a Rooms filter/selection, Assistance filter/sort/page/selection, and an Emergency broadcast/target selection where available. Navigate away and back. Records must load from REST, selections and administrator actions must remain usable, and there must be one shared authenticated Socket.IO connection for the session.
2. **Occupancy.** In the simulator, set 101 OCCUPIED, then AVAILABLE. Each real change persists and emits `occupancy.changed`; Rooms and Dashboard update without a manual refresh, and `GET /api/rooms` agrees. Resend unchanged status with menu 7; check for no duplicate occupancy record/event.
3. **Assistance.** Set 101 REQUESTED. Expect one persisted request, `assistance.created`, a Notification Center item via `notification.created`, and updated Assistance/Dashboard. Acknowledge then resolve the request in Assistance; expect `assistance.updated` on each status change and authoritative REST agreement. Check filters, sort, pagination, selection, and actions during rapid events.
4. **Device status.** Start a node from UNKNOWN and verify ONLINE in Device Monitoring, Rooms/Dashboard where relevant, and `device.status_changed`. Pause that node with menu 10; after the heartbeat timeout plus reconciliation interval, verify OFFLINE, `device.status_changed`, a device notification, Notification Center unread count, and Dashboard Recent Activity. Resume with menu 11; verify ONLINE and no duplicate records. Ensure the simulator's periodic transmissions do not mask the offline window.
5. **Notifications.** Check a device or emergency failure notification in administrator A's Notification Center and Dashboard Recent Activity. Sign in as B; compare the same notification and both unread counts. Mark it read as A; A's count decreases while B's does not. Verify `notification.created` for new notifications and authoritative `GET /api/notifications` results.
6. **Emergency.** In Emergency Control, create a broadcast targeting test rooms 101 and 102, or use the API requests above. Expect one broadcast and two PENDING targets, two `emergency.broadcast_updated` creation events, and authoritative progress counts. Send the authenticated simulated dispatch, acknowledgment, and failure reports above. Expect PENDING→DISPATCHED→ACKNOWLEDGED for DEV001, PENDING→FAILED for DEV002, an emergency failure notification, and updated Emergency Control, Notification Center, and Dashboard Recent Activity. Verify targets and progress with `GET /api/emergencies/{id}`. Preserve target selection during events. **These are simulated reports, not physical emergency delivery.**
7. **Burst and request overlap.** Create a multi-target test broadcast while Emergency Control is open; resend simulator state rapidly and perform an administrator operation while a REST refresh is in flight. Check one record per database entity, queued follow-up refresh, no repeated error dialogs, and intact selections.
8. **Rooms fallback.** With REST still reachable, temporarily interrupt only Socket.IO (for example, in a debugger or test network rule scoped to the test client), change room 101 through the authenticated simulator, and verify Rooms catches up at its disconnected 30-second fallback. Restore Socket.IO, then suppress one `occupancy.changed` delivery while keeping REST and the socket connected; verify the connected 120-second authoritative Rooms refresh recovers it. Record timestamps and the refresh trigger. Do not treat a timer recovery as event reception.

To prove an **event-triggered** update, capture the backend event ID/name, desktop `SocketIoRealtimeService` receive trace, the module event handler, and its following REST request. A UI change alone can come from a timer: Rooms fallback is 30 seconds disconnected and 120 seconds connected; other modules also have fallback timers. Measure and label each update source explicitly.

## Diagnostics and pass/fail checklist

With `REALTIME_DIAGNOSTICS=true`, inspect backend realtime authentication/publish logs and Socket.IO event IDs without printing credentials. Useful backend breakpoints: `realtime/publisher.py:publish_admin_event`, `realtime/handlers.py:authenticate_connection`, `services/device/heartbeat.py:record_heartbeat`, `services/device/monitoring.py:reconcile_offline_devices`, and `services/emergency_notification/broadcast.py` creation/dispatch/acknowledgment/failure methods. Useful desktop breakpoints: `Services/Realtime/SocketIoRealtimeService.cs:RegisterEventHandlers`, `Forms/UcRoom.cs:QueueRealtimeRefresh`, `Forms/Dashboard.cs:RealtimeService_NotificationCreated`, and the event handlers in `Forms/ucAssistanceRequest.cs`, `Forms/ucDeviceMonitoring.cs`, `Forms/ucEmergencyControl.cs`, and `Controls/NotificationCenter.cs`. Compare emitted envelope `event_id`, `schema_version`, event name, and payload with authoritative REST records.

| Check | Pass/Fail | Evidence or timing |
| --- | --- | --- |
| Isolated single-process backend and test credentials |  |  |
| Occupancy change, event reception, Rooms/Dashboard REST refresh |  |  |
| Assistance create, acknowledge, resolve, no duplicates |  |  |
| UNKNOWN→ONLINE→OFFLINE→ONLINE and device notification |  |  |
| Administrator-specific unread counts and Dashboard Recent Activity |  |  |
| Broadcast creation and two PENDING target events |  |  |
| Simulated DISPATCHED, ACKNOWLEDGED, FAILED, progress counts |  |  |
| Filters, sorting, paging, selection, CRUD, navigation |  |  |
| Event-driven refresh distinguished from fallback refresh |  |  |
| Rooms disconnected fallback and connected missed-event recovery |  |  |
| No duplicate records, overlapping refresh, or repeated dialogs |  |  |

## Restore and cleanup

Exit the simulator with menu 0, sign out and close the desktop, then stop the test backend. Remove only the isolated test database/records and test credentials. Remove the temporary shell environment variables (`BACKEND_URL`, `DEVICE_KEY_101`, `DEVICE_KEY_102`, `NODE_SIMULATOR_INTERVAL_SECONDS`) or close that shell. Restore the normal `.env`/configuration if a test-only checkout was not used; confirm the desktop is no longer pointed at the test service. Never delete or modify production records as cleanup.
