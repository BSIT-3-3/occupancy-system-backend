# Real-time Architecture Study Guide

This guide describes the implementation currently present in `occupancy-system-backend` and `occupancy-system-desktop`. It uses an example where Room 101 changes from `AVAILABLE` to `OCCUPIED`.

> Source references below are repository-relative paths and line numbers, checked against the current working tree. The Device Monitoring real-time client integration is **not implemented yet**: the backend publishes device status events, but the desktop interface currently declares only occupancy and assistance events.

## 1. Connection Establishment

### Backend setup

The shared Socket.IO extension is declared in `database/extensions.py` (`socketio = SocketIO()`). The Flask application factory initializes it in `database/__init__.py:148-161`:

```python
import realtime.handlers  # bind handlers before initialization

socketio.init_app(
    app,
    async_mode="threading",
    cors_allowed_origins=list(app.config["SOCKETIO_ALLOWED_ORIGINS"]) or None,
    manage_session=False,
)
```

The factory creates the app and configures its extensions. `server.py:14-17` creates the production app and registers REST blueprints and CLI commands. Its `__main__` block starts the server with `socketio.run(app, debug=False)` (`server.py:37-49`). This runs the REST and Socket.IO interfaces in the same backend process.

### Desktop setup and login

After REST login succeeds, `Forms/frmLogin.cs:40-51` creates the shared service with the existing API client's base URL and passes it into `MainForm`:

```csharp
var realtimeService = new SocketIoRealtimeService(_apiClient.BaseAddress);
var mainForm = new MainForm(result.access_token, _apiClient, result.User, realtimeService);
mainForm.Show();
```

Using the existing `ApiClient.BaseAddress` keeps REST and Socket.IO pointed at the same configured backend. The token only exists after successful login, so `MainForm.MainForm_Load` starts the connection with the authenticated user's token (`MainForm.cs:95-109`):

```csharp
try { await _realtimeService.ConnectAsync(_accessToken); }
catch (Exception error) { /* log type; REST remains available */ }
```

`SocketIoRealtimeService.ConnectAsync` captures the UI synchronization context, stores the token and its expiry, and launches its connection loop (`Services/Realtime/SocketIoRealtimeService.cs:61-78`). Each Socket.IO client is configured with the auth payload and WebSocket transport (`:274-285`):

```csharp
Auth = new Dictionary<string, string> { { "access_token", token } },
Transport = TransportProtocol.WebSocket,
Reconnection = false,
```

`Reconnection = false` means the service's own bounded connection loop manages reconnection; the Socket.IO library does not independently create another retry loop. The backend `realtime/handlers.py:13-55` reads `auth.access_token`, calls `validate_admin_access_token`, and admits only an active, authorized administrator with a valid session. On success it joins that socket to the `administrators` room and registers it for lifecycle checks. Missing or invalid tokens are rejected.

### Why one shared service?

`MainForm.cs:72-89` constructs the service once and passes that same instance to Dashboard, Assistance, and Rooms. For example:

```csharp
_room = new ucRoom(roomService, accesstoken, _realtimeService);
```

Modules subscribe to events; they do not create network clients. `MainForm_FormClosing` disconnects and disposes the shared service (`MainForm.cs:112-132`). This gives one authenticated Socket.IO connection per desktop session, while each screen owns only its own event handlers.

WebSocket is a persistent, two-way transport connection. Once connected, the server can send event frames over it without the desktop repeatedly issuing HTTP GET requests to ask whether anything changed. Socket.IO adds event names, acknowledgments/framing and connection behavior over the selected transport. REST remains in use for login, authoritative room reads, and normal CRUD operations.

## 2. Complete `occupancy.changed` Flow

### Sequence diagram

```mermaid
sequenceDiagram
    participant Node as Room Node / Gateway Bridge
    participant Route as Flask REST route
    participant Service as occupancy service
    participant DB as PostgreSQL
    participant Publisher as Admin event publisher
    participant Socket as Connected desktop Socket.IO client
    participant Realtime as SocketIoRealtimeService
    participant Room as ucRoom
    participant RoomAPI as RoomService / REST API

    Node->>Route: POST /api/occupancy/events + X-Device-Key
    Route->>Service: create_occupancy_event(validated JSON)
    Service->>DB: update Room 101, add history/log/notification
    Service->>DB: commit transaction
    Service->>Publisher: publish_admin_event(occupancy.changed, data)
    Publisher->>Publisher: revalidate administrator sockets in administrators room
    Publisher-->>Socket: emit event envelope to authorized socket ID
    Socket->>Realtime: client.On("occupancy.changed") callback
    Realtime->>Realtime: deserialize RealtimeEventEnvelope<OccupancyChangedData>
    Realtime-->>Room: raise OccupancyChanged on captured UI context
    Room->>Room: debounce/queue refresh; preserve selection and filters
    Room->>RoomAPI: GET rooms (authoritative REST read)
    RoomAPI-->>Room: latest RoomModel list
    Room->>Room: bind filtered/paged rows to DataGridView
```

### Backend: receive, validate, commit

The Gateway Bridge sends an HTTP request; the backend does not receive occupancy by Socket.IO. `api/occupancy/routes.py` defines `POST /events` under the occupancy blueprint (`:53-56`) and applies the device authentication decorator. Once the route validates the body, it calls `create_occupancy_event(data)`.

In `services/occupancy/events.py:38-62`, the service resolves the registered device and room, verifies the device belongs to that room and the room is active, records the previous status, updates room occupancy and last occupancy update, and adds an `OccupancyEvent`. It flushes so the new history ID is available. When the status differs, it also creates the existing notification and prepares the event data (`:76-88`).

The commit is the boundary (`services/occupancy/events.py:89-92`):

```python
db.session.commit()
if event_data is not None:
    publish_admin_event(OCCUPANCY_CHANGED, event_data)
```

If the status was unchanged, there is no `occupancy.changed` event. Failed database writes roll back and never reach the publishing line. The REST response still returns through the route to the sending gateway.

### Backend: publish to authorized desktops

`realtime/publisher.py:16-32` exposes `publish_admin_event()`. It wraps failures so Socket.IO publishing cannot undo a committed database operation. The publisher constructs a shared envelope (`:48-63`) with `event_id`, `schema_version`, UTC `timestamp`, and `data`. It inspects `administrators` room participants, revalidates their sessions (`:68-81`), and calls `socketio.emit(..., to=sid, namespace="/")` for authorized socket IDs (`:83-103`). No clients means there is no delivery; REST/database success remains intact.

The event data is created by `build_occupancy_changed_payload()` in `services/occupancy/events.py:20-35`. It includes room ID/number, device ID, previous and current occupancy states, occupancy event ID, and `last_occupancy_update`. The real-time envelope is an event notification, not a replacement REST response.

### Desktop: receive, dispatch, refresh

`Services/Realtime/SocketIoRealtimeService.cs:287-298` registers the Socket.IO callback:

```csharp
client.On(RealtimeEventNames.OccupancyChanged, response =>
{
    RealtimeEventEnvelope<OccupancyChangedData> envelope =
        response.GetValue<RealtimeEventEnvelope<OccupancyChangedData>>(0);
    Raise(OccupancyChanged,
        new RealtimeEventReceivedEventArgs<OccupancyChangedData>(envelope));
    return Task.CompletedTask;
});
```

`RealtimeEventNames.OccupancyChanged` is the centralized string `"occupancy.changed"` (`Services/Realtime/RealtimeEventNames.cs:3-8`). `GetValue<T>()` deserializes the JSON object into the generic envelope and the exact `OccupancyChangedData` fields (`Models/Realtime/RealtimeEventEnvelope.cs:6-19`, `OccupancyChangedData.cs:6-28`).

`Raise()` in `SocketIoRealtimeService.cs:379-397` invokes each local C# subscriber. It captures the login UI's `SynchronizationContext` and uses `context.Post()` so callbacks are posted to the WinForms UI context. It enumerates the current subscribers with `GetInvocationList()` and isolates a failing subscriber so it does not prevent later handlers from running.

`Forms/UcRoom.cs:68-73` subscribes once in the injected constructor. Its `RealtimeService_OccupancyChanged` handler logs receipt and queues a refresh (`:209-218`). The queue marshals with `BeginInvoke` if necessary (`:221-233`), coalesces rapid events with a short debounce (`:244-272`), and defers while an Add/Edit room operation is active. When the view is hidden, live refresh is skipped; the navigation handler in `MainForm.cs:345-351` calls `RefreshDataAsync()` when Rooms opens, so it loads current authoritative data then.

`ucRoom.RequestRoomsRefreshAsync` calls `RoomService.GetRoomsAsync` and then applies the current filters and selection (`Forms/UcRoom.cs:86-139`). `Services/RoomService.cs:16-19` makes `GET rooms` through `ApiClient`. `ApplyRoomFilters` preserves search/status filter, sorting, pagination, and selected room ID, then rebinds the `DataGridView` (`UcRoom.cs:141-207`).

**Key point:** the current desktop does not directly apply `OccupancyChangedData` to a cell. Socket.IO signals that relevant data changed; then the module performs a REST GET and displays the backend's current room state. This avoids treating possibly delayed/out-of-order event data as the authoritative record and reuses the existing API/service/binding path.

## 3. Service-to-UI Communication

| Component | Responsibility |
|---|---|
| `IRealtimeService` (`Services/Realtime/IRealtimeService.cs:7-19`) | Contract: connection state and typed .NET events (`OccupancyChanged`, assistance events, `ConnectionRestored`). Consumers depend on this interface. |
| `SocketIoRealtimeService` | Concrete Socket.IO client, JWT auth, connect/reconnect lifecycle, callback registration, deserialization, and UI-context dispatch. |
| `RealtimeEventNames` | Central constants used on both subscription registration and event comparisons; avoids spelling event names in modules. |
| `RealtimeEventEnvelope<TData>` | Generic common envelope; `TData` lets each event use its own payload model while sharing envelope fields. |
| `RealtimeEventReceivedEventArgs<TData>` | Wraps the typed envelope in standard .NET event args passed to subscribers. |
| `OccupancyChangedData` | C# representation of backend `data` keys. `[JsonPropertyName]` makes snake_case JSON map to the existing property names. |
| `MainForm` | Owns one shared service for the authenticated desktop session and injects it into modules; starts it after login and shuts it down on close. |
| `ucRoom` | Subscribes/unsubscribes, queues refreshes, calls existing service, and binds rows. |
| `RoomService` | REST abstraction for room operations; `GetRoomsAsync` retrieves the canonical list from `GET rooms`. |

An interface event is a subscription point: `ucRoom` writes `+= RealtimeService_OccupancyChanged`; the concrete service later raises that event when a matching Socket.IO packet arrives. `-=` in `UcRoom_Disposed` releases the reference when the view is disposed (`UcRoom.cs:280-294`). `EventHandler<TEventArgs>` standardizes the sender plus typed event details; `EventArgs` is the base type for those details.

## 4. Technical Concepts in This Codebase

- **Socket.IO and WebSocket:** The backend uses Flask-SocketIO; the desktop package uses `SocketIOClient`. The desktop explicitly selects WebSocket transport. Socket.IO is the event protocol/API, while WebSocket is the long-lived transport carrying those event packets.
- **`emit()` and `client.On()`:** `socketio.emit(event_name, envelope, to=sid, namespace="/")` in `realtime/publisher.py` sends an event from server to client. `client.On(name, callback)` in `SocketIoRealtimeService` registers the client's listener for that name.
- **Listener and callback:** The callback is invoked when the transport receives that event. It deserializes and raises the C# event; it does not run merely because a module was opened.
- **C# event / `EventHandler` / `EventArgs`:** A .NET event provides a typed local notification chain. `EventHandler<RealtimeEventReceivedEventArgs<OccupancyChangedData>>` defines the listener shape without coupling `ucRoom` to SocketIOClient internals.
- **`+=` / `-=`:** `+=` attaches the Room handler in `UcRoom.cs:70`; `-=` detaches it on disposal. If a long-lived service retains a disposed control's handler, it can retain the control too, so disposal cleanup matters.
- **Generics:** `RealtimeEventEnvelope<TData>` uses the same `event_id/schema_version/timestamp/data` shape for multiple event payload types. For occupancy, `TData` is `OccupancyChangedData`; for assistance it is `AssistanceEventData`.
- **JSON mapping:** Flask emits a JSON envelope. `System.Text.Json` maps the event into model objects; attributes such as `[JsonPropertyName("current_occupancy_status")]` keep backend snake_case names exact.
- **`Raise()` and `GetInvocationList()`:** The private `Raise` method is the bridge from Socket.IO callback to .NET event. `GetInvocationList()` retrieves each subscribed handler so exceptions can be caught per consumer.
- **`SynchronizationContext` / `context.Post()`:** Socket callbacks may originate off the UI thread. `ConnectAsync` captures the WinForms context, then `Raise` posts work back to it. Thus the Room event handler normally starts on the UI context.
- **`lock (_sync)`:** `SocketIoRealtimeService`'s connection loop, callbacks, and UI can touch shared client/token/state fields from different threads. The lock guards short reads/writes to that shared state; it should not be held while doing network work.
- **`CancellationTokenSource`:** The real-time service uses cancellation for logout/shutdown and its connection supervisor. `ucRoom` also uses a source to cancel its event debounce delay on disposal. Cancellation stops waiting/work where supported; it does not roll back already committed backend work.
- **Lifecycle and reconnection:** `ConnectAsync` starts the supervisor; a successful connection raises `ConnectionRestored` (including initial connect information); transport loss triggers bounded retries while the token remains usable; expiry/rejection stops retries. Room uses `ConnectionRestored` to fetch fresh REST state because events may have been missed while disconnected.
- **Debounce and queued refresh:** `ucRoom` waits briefly after incoming events and collapses a burst into a REST read. If a request is already underway, `_refreshQueued` ensures a later pass; if an editor is open, refresh waits until the operation completes. This reduces redundant GETs without dropping the final state.
- **`InvokeRequired` / `BeginInvoke`:** `ucRoom.QueueRealtimeRefresh` checks whether it is on the UI thread and schedules itself with `BeginInvoke` otherwise. The service already posts through the captured context, but this guard makes the control safe when refresh is queued from another call path too.

## 5. Visual Studio Breakpoint Walkthrough

Run the Flask server and desktop against the same backend, sign in, and open Rooms. Use the Node Simulator or another valid Gateway Bridge input to change Room 101 from `AVAILABLE` to `OCCUPIED`.

1. **`services/occupancy/events.py`, `create_occupancy_event()` around lines 50-62 and 84-91:** inspect `previous_status`, request `data["occupancy_status"]`, `status_changed`, `event_data`, then step over `db.session.commit()`. Confirm publishing occurs only after commit.
2. **`realtime/publisher.py`, `publish_admin_event()` / `_publish_admin_event()` around lines 16-25 and 48-92:** inspect `event_name`, `event_id`, envelope keys, recipient list and `authorized_recipients`. Do not inspect/log credentials.
3. **`Services/Realtime/SocketIoRealtimeService.cs`, `RegisterEventHandlers()` around lines 287-298:** break inside the callback. Inspect the event name, deserialized `envelope.event_id`, `envelope.data.room_id`, `room_number`, previous/current status. Confirm one callback for one backend event.
4. **`SocketIoRealtimeService.cs`, `Raise()` around lines 379-397:** inspect `context` (should be the WinForms context after login), subscriber count, and the handler being invoked.
5. **`Forms/UcRoom.cs`, handler/queue around lines 209-247:** inspect `IsModuleActive`, `_refreshInProgress`, `_refreshQueued`, and whether debounce is deferred because an Add/Edit is open.
6. **`UcRoom.RequestRoomsRefreshAsync()` around lines 101-123 and `RoomService.GetRoomsAsync()` at `Services/RoomService.cs:16-19`:** confirm GET `rooms` completes and returned Room 101 occupancy is `OCCUPIED`.
7. **`UcRoom.ApplyRoomFilters()` around lines 141-187:** inspect the filtered/paged `RoomManagementRow` list and confirm the grid is rebound while the selected room ID/filter remain intact.

If the backend commit breakpoint is hit but the desktop listener is not, check client `State`, authentication acceptance, network URL/transport and the publisher's authorized-recipient count. If the listener runs but the grid does not change, follow the queue, REST response, and `ApplyRoomFilters` breakpoints.

## 6. Applying the Pattern to Device Monitoring

The backend now publishes `device.status_changed` with its device connectivity payload, but the desktop's current `IRealtimeService` has no device event and `SocketIoRealtimeService.RegisterEventHandlers()` registers only occupancy and assistance names. `ucDeviceMonitoring` currently refreshes via REST on view open and a 15-second timer (`Forms/ucDeviceMonitoring.cs:15-17, 72-80, 83-133`); `MainForm` also has a separate 30-second monitoring summary timer (`MainForm.cs:64-67, 107-109`). Thus automatic device event reception is not verifiable or implemented in this desktop source yet.

For the future implementation, follow these responsibilities (no changes made here):

1. `Models/Realtime/DeviceStatusChangedData.cs`: model the backend's exact `data` field names and types.
2. `Services/Realtime/RealtimeEventNames.cs`: add the canonical `device.status_changed` constant.
3. `Services/Realtime/IRealtimeService.cs` and `SocketIoRealtimeService.cs`: expose and deserialize a typed event through the existing connection.
4. `MainForm.cs`: pass the same `_realtimeService` to `ucDeviceMonitoring`; do not instantiate a second Socket.IO client.
5. `Forms/ucDeviceMonitoring.cs`: subscribe/unsubscribe once, identify the device by `device_id`, update current connectivity and `last_communication_at` without touching room occupancy, preserve filters/selection/pagination, and perform UI work safely. After reconnect or while the control was hidden, reload authoritative `DeviceMonitoringService` data.

Whether to update one visible row in place or refresh the list depends on how the control's status filter, sort order, and page membership should react when a device changes status. It must not modify the room occupancy field; that is a separate domain value.

## Boundaries to Remember

- **REST:** login, occupancy submission from the node/gateway, fetching rooms, and CRUD.
- **Socket.IO:** backend-pushed event notification to authorized administrator desktop sessions.
- **Local C#:** deserialization, .NET event raising, debounce/queue, filtering, pagination and grid binding.
- Real-time delivery is not a durable event queue. Reconnection and opening a module trigger REST synchronization to recover current state.
- The backend publisher targets authenticated administrator sockets in the same running server process. The source confirms this; a deployment behind multiple worker processes would need shared Socket.IO coordination to broadcast across processes. No such infrastructure is currently configured.
