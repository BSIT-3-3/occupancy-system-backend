import time
from datetime import UTC, datetime, timedelta

from database.extensions import db
from database.models.device_status_log import DeviceStatusLog
from database.models.notification import Notification
from database.models.occupancy_event import OccupancyEvent
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.security.device_auth import hash_device_key


def test_status_parser_ignores_other_envelopes_and_bounds_diagnostics(monkeypatch, caplog):
    from api.gateway import bridge
    monkeypatch.setattr(bridge, "_last_rejection", float("-inf"))
    calls = []
    monkeypatch.setattr(bridge.requests, "post", lambda *a, **k: calls.append(a))
    bridge.process_message("RX|EM1|private-frame")
    bridge.process_message("HELLO|EM1|TX_DISABLED")
    assert not caplog.records
    for _ in range(10):
        bridge.process_message("RX|STATUS|private-fragment")
    assert len(caplog.records) == 1
    assert "private-fragment" not in caplog.text
    assert "fields=3" in caplog.text
    assert not calls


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
    assert pending.status_code == 404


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
        second_key = "test-device-key-TEST-DEV-002"
        app.config["DEVICE_API_KEY_HASHES"]["TEST-DEV-002"] = hash_device_key(second_key)

    timestamp = datetime.now(UTC).isoformat()
    for device_id, status in (
        (occupancy_data["device_id"], "OCCUPIED"),
        ("TEST-DEV-002", "AVAILABLE"),
    ):
        key = occupancy_data["device_key"] if device_id == occupancy_data["device_id"] else second_key
        response = client.post("/api/gateway/messages", headers={"X-Device-Key": key}, json={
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


def test_serial_bridge_preserves_node_identity_and_device_credentials(monkeypatch):
    from api.gateway import bridge

    class Response:
        status_code = 201

        def raise_for_status(self):
            pass

    forwarded = []
    monkeypatch.setattr(bridge, "DEVICES", {
        "101": {"room_id": 1, "device_id": "TEST-DEV-001", "device_key": "key-001"},
        "102": {"room_id": 2, "device_id": "TEST-DEV-002", "device_key": "key-002"},
    })
    monkeypatch.setattr(bridge.requests, "post", lambda url, **kwargs: (
        forwarded.append((url, kwargs)) or Response()
    ))
    bridge.last_occupancy_status.clear()
    bridge.last_assistance_status.clear()
    bridge.process_message("RX|STATUS|101|OCCUPIED|NONE|0")
    bridge.process_message("RX|STATUS|102|AVAILABLE|NONE|0")
    heartbeats = [item for item in forwarded if item[0].endswith("/heartbeat")]
    occupancy = [item for item in forwarded if item[0] == bridge.OCCUPANCY_API_URL]
    assert [item[0] for item in heartbeats] == [
        f"{bridge.HEARTBEAT_API_URL}/TEST-DEV-001/heartbeat",
        f"{bridge.HEARTBEAT_API_URL}/TEST-DEV-002/heartbeat",
    ]
    assert [item[1]["headers"]["X-Device-Key"] for item in heartbeats] == [
        "key-001", "key-002"
    ]
    assert all("json" not in item[1] and item[1]["timeout"] == 5 for item in heartbeats)
    assert [request[1]["json"]["device_id"] for request in occupancy] == [
        "TEST-DEV-001", "TEST-DEV-002"
    ]
    assert [request[1]["headers"]["X-Device-Key"] for request in occupancy] == [
        "key-001", "key-002"
    ]


def test_valid_unchanged_status_still_heartbeats_but_suppresses_duplicate_operations(
    app, client, occupancy_data, monkeypatch
):
    import requests

    from api.gateway import bridge

    class ClientResponse:
        def __init__(self, response):
            self.status_code = response.status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

    forwarded = []

    def post(url, **kwargs):
        forwarded.append((url, kwargs))
        client_kwargs = dict(kwargs)
        client_kwargs.pop("timeout", None)
        return ClientResponse(client.post(url, **client_kwargs))

    monkeypatch.setattr(bridge.requests, "post", post)
    monkeypatch.setattr(bridge, "DEVICES", {
        "101": {
            "room_id": occupancy_data["room_id"],
            "device_id": occupancy_data["device_id"],
            "device_key": occupancy_data["device_key"],
        }
    })
    monkeypatch.setattr(bridge, "last_occupancy_status", {})
    monkeypatch.setattr(bridge, "last_assistance_status", {})

    frame = "RX|STATUS|101|OCCUPIED|REQUESTED|0"
    bridge.process_message(frame)
    with app.app_context():
        first_timestamp = db.session.get(
            RoomDevice, occupancy_data["device_id"]
        ).last_communication_at
    time.sleep(0.002)
    bridge.process_message(frame)

    heartbeat_url = f"{bridge.HEARTBEAT_API_URL}/{occupancy_data['device_id']}/heartbeat"
    heartbeats = [item for item in forwarded if item[0] == heartbeat_url]
    occupancy = [item for item in forwarded if item[0] == bridge.OCCUPANCY_API_URL]
    assistance = [item for item in forwarded if item[0] == bridge.ASSISTANCE_API_URL]
    assert len(heartbeats) == 2
    assert all(item[1]["headers"] == {"X-Device-Key": occupancy_data["device_key"]}
               for item in heartbeats)
    assert len(occupancy) == len(assistance) == 1
    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        assert device.current_status == "ONLINE"
        assert device.last_communication_at > first_timestamp
        assert db.session.query(DeviceStatusLog).filter_by(
            device_id=device.device_id
        ).count() == 1
        assert db.session.query(Notification).filter_by(
            notification_type="DEVICE_ONLINE"
        ).count() == 1
        assert db.session.query(OccupancyEvent).filter_by(
            device_id=device.device_id
        ).count() == 1


def test_invalid_or_unmapped_simulator_packets_do_not_heartbeat(monkeypatch):
    import importlib

    import node_simulator
    from api.gateway import bridge

    node_simulator = importlib.reload(node_simulator)
    assert callable(node_simulator.process_message)
    calls = []
    monkeypatch.setattr(bridge.requests, "post", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(bridge, "DEVICES", {
        "101": {"room_id": 1, "device_id": "TEST-DEV-001", "device_key": "key"}
    })
    bridge.process_message("RX|STATUS|101|INVALID|NONE|0")
    bridge.process_message("RX|STATUS|999|AVAILABLE|NONE|0")
    bridge.process_message("RX|STATUS|101|AVAILABLE|NONE")
    assert calls == []


def test_heartbeat_failure_does_not_block_occupancy_or_assistance(monkeypatch):
    import requests

    from api.gateway import bridge

    calls = []

    class Response:
        status_code = 201

        def raise_for_status(self):
            pass

    def post(url, **kwargs):
        calls.append(url)
        if url.endswith("/heartbeat"):
            raise requests.Timeout("heartbeat timeout")
        return Response()

    monkeypatch.setattr(bridge.requests, "post", post)
    monkeypatch.setattr(bridge, "DEVICES", {
        "101": {"room_id": 1, "device_id": "TEST-DEV-001", "device_key": "key"}
    })
    monkeypatch.setattr(bridge, "last_occupancy_status", {})
    monkeypatch.setattr(bridge, "last_assistance_status", {})
    bridge.process_message("RX|STATUS|101|OCCUPIED|REQUESTED|0")

    assert calls == [
        f"{bridge.HEARTBEAT_API_URL}/TEST-DEV-001/heartbeat",
        bridge.OCCUPANCY_API_URL,
        bridge.ASSISTANCE_API_URL,
    ]
    assert bridge.last_occupancy_status["101"] == "OCCUPIED"
    assert bridge.last_assistance_status["101"] == "REQUESTED"


def test_device_authentication_fails_closed_when_device_key_is_unconfigured(
    app, unauthenticated_client, occupancy_data
):
    app.config["DEVICE_API_KEY_HASHES"].pop(occupancy_data["device_id"])
    response = unauthenticated_client.post("/api/gateway/messages", json={
        "gateway_id": "GW-1",
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
        "timestamp": datetime.now(UTC).isoformat(),
    }, headers={"X-Device-Key": occupancy_data["device_key"]})
    assert response.status_code == 401
