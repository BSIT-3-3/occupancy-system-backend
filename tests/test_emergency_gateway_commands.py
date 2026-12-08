from database.extensions import db
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.security.device_auth import hash_device_key

DEVICE_KEYS = {"DEV101": "test-device-key-DEV101", "DEV102": "test-device-key-DEV102"}


def _seed(app):
    with app.app_context():
        rooms = [
            Room(room_number=str(number), room_name=f"Room {number}")
            for number in (101, 102)
        ]
        db.session.add_all(rooms)
        db.session.flush()
        for room, number in zip(rooms, (101, 102), strict=True):
            db.session.add(
                RoomDevice(
                    device_id=f"DEV{number}",
                    device_code=f"CODE{number}",
                    room_id=room.room_id,
                    registration_status="REGISTERED",
                )
            )
        db.session.commit()
        app.config["DEVICE_API_KEY_HASHES"].update({
            device_id: hash_device_key(key) for device_id, key in DEVICE_KEYS.items()
        })
        return [room.room_id for room in rooms]


def test_confirmation_recipients_and_gateway_delivery(
    app, client, unauthenticated_client
):
    room_ids = _seed(app)
    url = "/api/emergencies"
    payload = {
        "message_text": "Evacuate now",
        "target_room_ids": [room_ids[0]],
        "target_device_ids": ["DEV102"],
    }
    unconfirmed = client.post(url, json=payload)
    assert unconfirmed.status_code == 400

    sent = client.post(url, json={**payload, "confirmed": True})
    assert sent.status_code == 201
    broadcast_id = sent.json["broadcast_id"]
    assert {target["room_id"] for target in sent.json["targets"]} == set(room_ids)
    by_room = {target["room_id"]: target for target in sent.json["targets"]}
    assert by_room[room_ids[1]]["recipient_device_id"] == "DEV102"
    assert client.get(url).json[0]["broadcast_id"] == broadcast_id
    assert client.get(f"{url}/{broadcast_id}").json["message_text"] == "Evacuate now"

    pending_url = "/api/gateway/devices/DEV102/emergency-broadcasts/pending"
    unauthorized = unauthenticated_client.get(pending_url)
    assert unauthorized.status_code == 401
    headers = {"X-Device-Key": DEVICE_KEYS["DEV102"]}
    pending = unauthenticated_client.get(pending_url, headers=headers)
    assert pending.status_code == 200
    assert pending.json["items"] == [
        {
            "broadcast_id": broadcast_id,
            "target_id": pending.json["items"][0]["target_id"],
            "room_id": room_ids[1],
            "device_id": "DEV102",
            "message_text": "Evacuate now",
        }
    ]

    command_url = f"/api/gateway/devices/DEV102/emergency-broadcasts/{broadcast_id}"
    dispatched = unauthenticated_client.post(f"{command_url}/dispatch", headers=headers)
    assert dispatched.status_code == 200
    assert dispatched.json["delivery_status"] == "DISPATCHED"
    assert unauthenticated_client.get(pending_url, headers=headers).json["items"] == []

    failed = unauthenticated_client.post(
        f"{command_url}/result",
        headers=headers,
        json={"status": "FAILED", "reason": "Radio timeout"},
    )
    assert failed.status_code == 200
    assert failed.json["failure_reason"] == "Radio timeout"
    assert (
        client.get(f"{url}/{broadcast_id}").json["targets"][1]["delivery_status"]
        == "FAILED"
    )


def test_invalid_device_selection_does_not_create_broadcast(app, client):
    _seed(app)
    response = client.post(
        "/api/emergencies",
        json={
            "message_text": "Alert",
            "target_device_ids": ["UNKNOWN"],
            "confirmed": True,
        },
    )
    assert response.status_code == 400
    assert response.json["invalid_device_ids"] == ["UNKNOWN"]
