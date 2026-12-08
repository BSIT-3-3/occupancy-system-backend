from datetime import UTC, datetime, timedelta

from database.extensions import db
from database.models.device_status_log import DeviceStatusLog
from database.models.occupancy_event import OccupancyEvent
from database.models.room import Room
from database.models.room_device import RoomDevice


def test_gateway_message_is_idempotent_and_updates_dashboard(
    app, client, occupancy_data
):
    now = datetime.now(UTC)
    payload = {
        "gateway_id": "GW-1",
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
        "timestamp": now.isoformat(),
    }
    headers = {"X-Gateway-Key": occupancy_data["device_key"]}
    first = client.post("/api/gateway/messages", json=payload, headers=headers)
    repeated = client.post("/api/gateway/messages", json=payload, headers=headers)
    assert first.status_code == 201
    assert repeated.status_code == 200
    assert (
        repeated.json["event"]["occupancy_event_id"]
        == first.json["event"]["occupancy_event_id"]
    )

    with app.app_context():
        assert db.session.query(OccupancyEvent).count() == 1
        assert db.session.query(DeviceStatusLog).count() == 1
        assert (
            db.session.get(RoomDevice, occupancy_data["device_id"]).current_status
            == "ONLINE"
        )
        assert (
            db.session.get(Room, occupancy_data["room_id"]).occupancy_status
            == "OCCUPIED"
        )
    summary = client.get("/api/dashboard/summary")
    assert summary.json["room_counts"]["occupied_count"] == 1

    stale = client.post(
        "/api/gateway/messages",
        json={
            **payload,
            "occupancy_status": "AVAILABLE",
            "timestamp": (now - timedelta(minutes=1)).isoformat(),
        },
        headers=headers,
    )
    assert stale.status_code == 409
    with app.app_context():
        assert db.session.query(OccupancyEvent).count() == 1
        assert (
            db.session.get(Room, occupancy_data["room_id"]).occupancy_status
            == "OCCUPIED"
        )


def test_gateway_heartbeat_requires_device_key_and_validates_body(
    client, occupancy_data
):
    route = f"/api/gateway/devices/{occupancy_data['device_id']}/heartbeat"
    assert client.post(route).status_code == 401
    headers = {"X-Gateway-Key": occupancy_data["device_key"]}
    assert (
        client.post(route, json={"status": "ONLINE"}, headers=headers).status_code
        == 400
    )
    response = client.post(route, headers=headers)
    assert response.status_code == 200
    assert response.json["current_status"] == "ONLINE"


def test_gateway_rejects_invalid_message_and_inactive_room_command_poll(
    app, client, occupancy_data
):
    payload = {
        "gateway_id": "GW-1",
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
        "timestamp": "2026-12-01T10:00:00",
    }
    headers = {"X-Gateway-Key": occupancy_data["device_key"]}
    assert (
        client.post("/api/gateway/messages", json=payload, headers=headers).status_code
        == 400
    )
    assert (
        client.post(
            "/api/gateway/messages",
            json={**payload, "timestamp": "2026-12-01T10:00:00+00:00", "extra": True},
            headers=headers,
        ).status_code
        == 400
    )

    with app.app_context():
        db.session.get(Room, occupancy_data["room_id"]).is_active = False
        db.session.commit()
    pending = client.get(
        f"/api/gateway/devices/{occupancy_data['device_id']}/emergency-broadcasts/pending",
        headers=headers,
    )
    assert pending.status_code == 403


def test_one_gateway_records_events_from_two_registered_nodes(app, client, occupancy_data):
    with app.app_context():
        second_room = Room(room_number="TEST-ROOM-002", room_name="Second Room")
        db.session.add(second_room)
        db.session.flush()
        second_room_id = second_room.room_id
        db.session.add(RoomDevice(
            device_id="TEST-DEV-002",
            room_id=second_room_id,
            device_code="TEST-CODE-002",
            registration_status="REGISTERED",
        ))
        db.session.commit()

    headers = {"X-Gateway-Key": app.config["GATEWAY_API_KEY"]}
    timestamp = datetime.now(UTC).isoformat()
    for device_id, status in (
        (occupancy_data["device_id"], "OCCUPIED"),
        ("TEST-DEV-002", "AVAILABLE"),
    ):
        response = client.post("/api/gateway/messages", headers=headers, json={
            "gateway_id": "GW-1",
            "device_id": device_id,
            "event_type": "MOTION_DETECTED",
            "occupancy_status": status,
            "timestamp": timestamp,
        })
        assert response.status_code == 201

    with app.app_context():
        events = db.session.query(OccupancyEvent).order_by(OccupancyEvent.device_id).all()
        assert [(item.device_id, item.room_id) for item in events] == [
            (occupancy_data["device_id"], occupancy_data["room_id"]),
            ("TEST-DEV-002", second_room_id),
        ]
        assert db.session.get(Room, occupancy_data["room_id"]).occupancy_status == "OCCUPIED"
        assert db.session.get(Room, second_room_id).occupancy_status == "AVAILABLE"


def test_serial_bridge_preserves_node_identity(monkeypatch):
    from api.gateway import bridge

    forwarded = []
    monkeypatch.setattr(bridge, "send_event", lambda path, payload: forwarded.append((path, payload)))
    bridge.process_message("RX|OCCUPANCY,TEST-DEV-001,MOTION_DETECTED,OCCUPIED")
    bridge.process_message("RX|OCCUPANCY,TEST-DEV-002,MOTION_DETECTED,AVAILABLE")
    assert [payload["device_id"] for _, payload in forwarded] == [
        "TEST-DEV-001", "TEST-DEV-002"
    ]
    assert all(path == "/api/gateway/messages" for path, _ in forwarded)


def test_gateway_authentication_fails_closed_when_unconfigured(app, unauthenticated_client):
    app.config["GATEWAY_API_KEY"] = None
    response = unauthenticated_client.post("/api/gateway/messages", json={})
    assert response.status_code == 503
    assert response.json == {"error": "Gateway authentication is not configured"}


def test_serial_bridge_uses_gateway_credential(monkeypatch, app):
    from api.gateway import bridge

    class Response:
        status_code = 201

        def raise_for_status(self):
            pass

    sent = []
    monkeypatch.setattr(bridge, "GATEWAY_API_KEY", app.config["GATEWAY_API_KEY"])
    monkeypatch.setattr(bridge.requests, "post", lambda url, **kwargs: (
        sent.append((url, kwargs)) or Response()
    ))
    bridge.process_message("RX|OCCUPANCY,TEST-DEV-002,MOTION_DETECTED,OCCUPIED")
    assert sent[0][1]["headers"] == {"X-Gateway-Key": app.config["GATEWAY_API_KEY"]}
    assert sent[0][1]["json"]["device_id"] == "TEST-DEV-002"
