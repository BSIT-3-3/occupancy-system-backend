from database.extensions import db
from database.models.assistance_request import AssistanceRequest
from database.models.occupancy_event import OccupancyEvent
from database.models.room import Room
from database.models.room_device import RoomDevice


def test_occupancy_history_and_changes_require_admin(unauthenticated_client):
    for method, path in (
        ("get", "/api/occupancy/events/1"),
        ("put", "/api/occupancy/events/1"),
        ("delete", "/api/occupancy/events/1"),
    ):
        assert getattr(unauthenticated_client, method)(path).status_code == 401


def test_assistance_requires_gateway_key_and_admin_for_management(
    app, client, unauthenticated_client, occupancy_data
):
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
    }
    route = "/assistance-requests"

    assert unauthenticated_client.post(route, json=payload).status_code == 401
    assert unauthenticated_client.post(
        route, json=payload, headers={"X-Gateway-Key": "incorrect"}
    ).status_code == 401
    assert unauthenticated_client.post(
        route,
        json={**payload, "room_id": payload["room_id"] + 1},
        headers={"X-Gateway-Key": occupancy_data["device_key"]},
    ).status_code == 400

    created = unauthenticated_client.post(
        route, json=payload, headers={"X-Gateway-Key": occupancy_data["device_key"]}
    )
    assert created.status_code == 201
    request_id = created.json["assistance_request_id"]
    with app.app_context():
        assert db.session.get(AssistanceRequest, request_id).status == "PENDING"

    for path in (route, f"{route}/{request_id}"):
        assert unauthenticated_client.get(path).status_code == 401
        assert client.get(path).status_code == 200
    assert unauthenticated_client.put(
        f"{route}/{request_id}", json={"status": "ACKNOWLEDGED"}
    ).status_code == 401
    assert client.put(
        f"{route}/{request_id}", json={"status": "ACKNOWLEDGED"}
    ).status_code == 200


def test_gateway_occupancy_requires_key_and_registered_active_device(
    app, unauthenticated_client, occupancy_data
):
    payload = {
        "gateway_id": "GATEWAY-1",
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
        "timestamp": "2026-12-01T10:00:00+00:00",
    }
    route = "/api/gateway/messages"
    assert unauthenticated_client.post(route, json=payload).status_code == 401
    assert unauthenticated_client.post(
        route, json=payload, headers={"X-Gateway-Key": "incorrect"}
    ).status_code == 401
    assert unauthenticated_client.post(
        route,
        json={**payload, "device_id": "UNKNOWN"},
        headers={"X-Gateway-Key": occupancy_data["device_key"]},
    ).status_code == 404

    accepted = unauthenticated_client.post(
        route, json=payload, headers={"X-Gateway-Key": occupancy_data["device_key"]}
    )
    assert accepted.status_code == 201
    with app.app_context():
        assert db.session.query(OccupancyEvent).count() == 1
        assert db.session.get(Room, occupancy_data["room_id"]).occupancy_status == "OCCUPIED"

        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.registration_status = "DEACTIVATED"
        db.session.commit()

    assert unauthenticated_client.post(
        route, json=payload, headers={"X-Gateway-Key": occupancy_data["device_key"]}
    ).status_code == 403
