from datetime import UTC, datetime, timedelta

from database.extensions import db
from database.models.notification import Notification
from database.models.room_device import RoomDevice
from services.device.monitoring import reconcile_offline_devices


def test_notification_polling_auth_validation_and_paging(
    app, client, unauthenticated_client, occupancy_data
):
    url = "/api/notifications"
    assert unauthenticated_client.get(url).status_code == 401
    assert client.get(f"{url}?limit=0").status_code == 400
    assert client.get(f"{url}?after_id=-1").status_code == 400
    assert client.get(f"{url}?limit=abc").status_code == 400
    assert client.get(url).json == {"items": [], "next_cursor": None}

    headers = {"X-Device-Key": occupancy_data["device_key"]}
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
    }
    for _ in range(3):
        assert (
            unauthenticated_client.post(
                "/assistance-requests", json=payload, headers=headers
            ).status_code
            == 201
        )

    recent = client.get(f"{url}?limit=2").json
    assert len(recent["items"]) == 2
    assert recent["items"][0]["notification_id"] > recent["items"][1]["notification_id"]
    first_id = recent["items"][1]["notification_id"] - 1
    page_one = client.get(f"{url}?after_id={first_id}&limit=1").json
    page_two = client.get(f"{url}?after_id={page_one['next_cursor']}&limit=1").json
    assert (
        page_one["items"][0]["notification_id"] + 1
        == page_two["items"][0]["notification_id"]
    )
    assert page_one["items"][0]["notification_type"] == "ASSISTANCE_REQUESTED"


def test_gateway_occupancy_and_heartbeat_notifications_are_not_duplicated(
    app, client, unauthenticated_client, occupancy_data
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
    assert (
        unauthenticated_client.post(
            "/api/gateway/messages", json=payload, headers=headers
        ).status_code
        == 201
    )
    assert (
        unauthenticated_client.post(
            "/api/gateway/messages", json=payload, headers=headers
        ).status_code
        == 200
    )
    assert (
        unauthenticated_client.post(
            f"/api/gateway/devices/{occupancy_data['device_id']}/heartbeat",
            headers=headers,
        ).status_code
        == 200
    )
    assert [
        item["notification_type"]
        for item in client.get("/api/notifications").json["items"]
    ] == ["OCCUPANCY_CHANGED", "DEVICE_ONLINE"]

    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.last_communication_at = now - timedelta(minutes=10)
        db.session.commit()
        assert reconcile_offline_devices(120, now=now) == 1
        assert reconcile_offline_devices(120, now=now) == 0
        assert (
            db.session.query(Notification)
            .filter_by(notification_type="DEVICE_OFFLINE")
            .count()
            == 1
        )


def test_direct_occupancy_notifies_only_on_status_change(
    client, unauthenticated_client, occupancy_data
):
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
    }
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    for _ in range(2):
        assert (
            unauthenticated_client.post(
                "/api/occupancy/events", json=payload, headers=headers
            ).status_code
            == 201
        )
    items = client.get("/api/notifications").json["items"]
    assert [item["notification_type"] for item in items] == ["OCCUPANCY_CHANGED"]


def test_broadcast_and_first_gateway_failure_create_notifications(
    app, client, unauthenticated_client, occupancy_data
):
    broadcast = client.post(
        "/api/emergencies",
        json={
            "message_text": "Evacuate now",
            "target_room_ids": [occupancy_data["room_id"]],
            "confirmed": True,
        },
    )
    assert broadcast.status_code == 201
    url = (
        f"/api/gateway/devices/{occupancy_data['device_id']}"
        f"/emergency-broadcasts/{broadcast.json['broadcast_id']}/result"
    )
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    for _ in range(2):
        assert (
            unauthenticated_client.post(
                url,
                headers=headers,
                json={"status": "FAILED", "reason": "Radio timeout"},
            ).status_code
            == 200
        )
    with app.app_context():
        assert db.session.query(Notification).count() == 2
    assert {
        item["notification_type"]
        for item in client.get("/api/notifications").json["items"]
    } == {"EMERGENCY_BROADCAST", "GATEWAY_COMMAND_FAILED"}
