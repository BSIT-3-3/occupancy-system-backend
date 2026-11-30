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
    headers = {"X-Device-Key": occupancy_data["device_key"]}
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
    headers = {"X-Device-Key": occupancy_data["device_key"]}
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
    headers = {"X-Device-Key": occupancy_data["device_key"]}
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
