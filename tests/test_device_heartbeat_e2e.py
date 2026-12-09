"""Loopback HTTP integration for the Simulator -> Bridge -> backend lifecycle."""

import queue
import threading
import time
from datetime import UTC, datetime, timedelta

import requests
from flask_jwt_extended import create_access_token
from socketio import Client as SocketIOClient
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from api import register_blueprints
from cli import register_cli_commands
from database import create_app
from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.assistance_request import AssistanceRequest
from database.models.device_status_log import DeviceStatusLog
from database.models.notification import Notification
from database.models.occupancy_event import OccupancyEvent
from database.models.role import Role
from database.models.room import Room
from database.models.room_device import RoomDevice
from database.models.user import User
from database.models.user_session import UserSession
from node_simulator import NodeSimulator
from services.security.device_auth import hash_device_key


def _wait_until(predicate, timeout=4, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    assert predicate()


def _next_event(events, expected_name, timeout=3, pending=None):
    pending = pending if pending is not None else []
    for index, (name, payload) in enumerate(pending):
        if name == expected_name:
            pending.pop(index)
            return payload
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        try:
            name, payload = events.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            break
        seen.append(name)
        if name == expected_name:
            assert payload["event_id"]
            assert payload["schema_version"] == 1
            assert payload["data"]
            return payload
        pending.append((name, payload))
    raise AssertionError(
        f"Did not receive {expected_name}; received events: {seen}"
    )


def _assert_device_transition(envelope, device_id, previous, current, reason):
    data = envelope["data"]
    assert set(data) == {
        "device_id",
        "room_id",
        "room_number",
        "previous_status",
        "current_status",
        "last_communication_at",
        "changed_at",
        "reason",
        "device_status_id",
    }
    assert data["device_id"] == device_id
    assert data["previous_status"] == previous
    assert data["current_status"] == current
    assert data["reason"] == reason
    assert data["device_status_id"]


def test_simulator_bridge_http_socketio_and_reconciliation_lifecycle(tmp_path):
    from api.gateway import bridge
    from services.device.reconciliation_worker import (
        start_reconciliation_worker,
        stop_reconciliation_worker,
    )

    database_path = str(tmp_path / "heartbeat-e2e.sqlite").replace("\\", "/")
    device_keys = {
        "E2E-DEV-101": "test-only-e2e-device-key-101",
        "E2E-DEV-102": "test-only-e2e-device-key-102",
    }
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///" + database_path,
            "JWT_SECRET_KEY": "test-only-secret-key-material-at-least-32-characters",
            "DEVICE_API_KEY_HASHES": {
                device_id: hash_device_key(key)
                for device_id, key in device_keys.items()
            },
            "RATELIMIT_ENABLED": False,
            "DEVICE_HEARTBEAT_TIMEOUT_SECONDS": 0.55,
            "DEVICE_RECONCILIATION_INTERVAL_SECONDS": 0.04,
            "SOCKETIO_AUTH_CHECK_INTERVAL": 0.1,
        }
    )
    register_blueprints(app)
    register_cli_commands(app)

    with app.app_context():
        db.create_all()
        admin_role = Role(role_name="ADMIN", description="Test administrator")
        db.session.add(admin_role)
        db.session.flush()
        admin = User(
            username="heartbeat-e2e-admin",
            password=generate_password_hash("test-only-password"),
            role_id=admin_role.role_id,
            status="ACTIVE",
        )
        db.session.add(admin)
        db.session.flush()
        admin_session = UserSession(
            user_id=admin.user_id,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        db.session.add(admin_session)
        rooms = [
            Room(
                room_number="E2E-101",
                room_name="Heartbeat Integration Room 101",
                occupancy_status="AVAILABLE",
                is_active=True,
            ),
            Room(
                room_number="E2E-102",
                room_name="Heartbeat Integration Room 102",
                occupancy_status="AVAILABLE",
                is_active=True,
            ),
        ]
        db.session.add_all(rooms)
        db.session.flush()
        devices = [
            RoomDevice(
                device_id=device_id,
                room_id=rooms[index].room_id,
                device_code=f"E2E-CODE-{index + 101}",
                registration_status="REGISTERED",
                current_status="UNKNOWN",
            )
            for index, device_id in enumerate(device_keys)
        ]
        db.session.add_all(devices)
        db.session.flush()
        assert all(device.current_status == "UNKNOWN" for device in devices)
        token = create_access_token(
            identity=str(admin.user_id),
            additional_claims={"sid": admin_session.session_id},
            expires_delta=timedelta(minutes=10),
        )
        db.session.commit()
        room_ids = [room.room_id for room in rooms]

    # Flask-SocketIO's init_app already wraps app.wsgi_app and attaches the
    # flask.app environ required by its authenticated connection handlers.
    http_server = make_server("127.0.0.1", 0, app.wsgi_app, threaded=True)
    port = http_server.server_port
    base_url = f"http://127.0.0.1:{port}"
    server_thread = threading.Thread(target=http_server.serve_forever, daemon=True)

    old_device_map = bridge.DEVICES
    old_heartbeat_url = bridge.HEARTBEAT_API_URL
    old_occupancy_url = bridge.OCCUPANCY_API_URL
    old_assistance_url = bridge.ASSISTANCE_API_URL
    old_occupancy_cache = bridge.last_occupancy_status
    old_assistance_cache = bridge.last_assistance_status
    bridge.DEVICES = {
        "101": {
            "room_id": room_ids[0],
            "device_id": "E2E-DEV-101",
            "device_key": device_keys["E2E-DEV-101"],
        },
        "102": {
            "room_id": room_ids[1],
            "device_id": "E2E-DEV-102",
            "device_key": device_keys["E2E-DEV-102"],
        },
    }
    bridge.HEARTBEAT_API_URL = f"{base_url}/api/gateway/devices"
    bridge.OCCUPANCY_API_URL = f"{base_url}/api/occupancy/events"
    bridge.ASSISTANCE_API_URL = f"{base_url}/assistance-requests"
    bridge.last_occupancy_status = {}
    bridge.last_assistance_status = {}

    nodes = {
        "101": {"occupancy": "OCCUPIED", "assistance": "NONE", "emergency": "0"},
        "102": {"occupancy": "AVAILABLE", "assistance": "NONE", "emergency": "0"},
    }
    simulator = NodeSimulator(
        nodes,
        bridge.process_message,
        interval_seconds=0.08,
        output=lambda _message: None,
    )
    realtime_events = queue.Queue()
    realtime_client = SocketIOClient(reconnection=False, logger=False, engineio_logger=False)
    for event_name in (
        "device.status_changed",
        "occupancy.changed",
        "assistance.created",
        "assistance.updated",
    ):
        realtime_client.on(
            event_name,
            lambda payload, name=event_name: realtime_events.put((name, payload)),
        )

    worker = None
    try:
        server_thread.start()
        realtime_client.connect(
            base_url,
            auth={"access_token": token},
            transports=["polling"],
            wait_timeout=4,
        )
        assert realtime_client.connected
        worker = start_reconciliation_worker(app)
        assert simulator.start_all() == ["101", "102"]

        # Initial device communication is a real Bridge HTTP heartbeat.
        _wait_until(lambda: _database_status(app, "E2E-DEV-101") == "ONLINE")
        _wait_until(lambda: _database_status(app, "E2E-DEV-102") == "ONLINE")
        assert _api_status(base_url, token, "E2E-DEV-101") == "ONLINE"
        assert _api_status(base_url, token, "E2E-DEV-102") == "ONLINE"
        pending_events = []
        initial_device_events = [
            _next_event(
                realtime_events,
                "device.status_changed",
                pending=pending_events,
            )
            for _ in range(2)
        ]
        assert {
            event["data"]["device_id"] for event in initial_device_events
        } == {"E2E-DEV-101", "E2E-DEV-102"}
        for event in initial_device_events:
            _assert_device_transition(
                event,
                event["data"]["device_id"],
                "UNKNOWN",
                "ONLINE",
                "HEARTBEAT",
            )
        initial_occupancy_event = _next_event(
            realtime_events, "occupancy.changed", pending=pending_events
        )
        assert initial_occupancy_event["data"]["current_occupancy_status"] == "OCCUPIED"

        first_timestamp = _api_last_communication(base_url, token, "E2E-DEV-101")
        time.sleep(0.3)
        latest_timestamp = _api_last_communication(base_url, token, "E2E-DEV-101")
        assert latest_timestamp > first_timestamp
        assert _api_status(base_url, token, "E2E-DEV-101") == "ONLINE"
        assert realtime_events.empty()

        # A live assistance transition goes from Simulator through Bridge/REST,
        # commits, and is delivered to the authenticated Socket.IO client.
        assert simulator.update_node("101", "assistance", "REQUESTED")
        created_event = _next_event(
            realtime_events, "assistance.created", pending=pending_events
        )
        assistance_id = created_event["data"]["assistance_request_id"]
        updated = requests.put(
            f"{base_url}/assistance-requests/{assistance_id}",
            json={"status": "ACKNOWLEDGED"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=3,
        )
        assert updated.status_code == 200
        updated_event = _next_event(
            realtime_events, "assistance.updated", pending=pending_events
        )
        assert updated_event["data"]["assistance_request_id"] == assistance_id

        # Repeated unchanged packets refresh connectivity without duplicating
        # occupancy, assistance, or ONLINE transition records.
        with app.app_context():
            db.session.expire_all()
            assert db.session.query(OccupancyEvent).filter_by(
                device_id="E2E-DEV-101"
            ).count() == 1
            assert db.session.query(AssistanceRequest).filter_by(
                assistance_request_id=assistance_id
            ).count() == 1
            assert db.session.query(DeviceStatusLog).filter_by(
                device_id="E2E-DEV-101"
            ).count() == 1
            assert db.session.query(ActivityLog).filter_by(
                event_type="DEVICE_ONLINE", device_id="E2E-DEV-101"
            ).count() == 1
            assert db.session.query(Notification).filter_by(
                notification_type="DEVICE_ONLINE"
            ).count() == 2

        # Invalid device credentials are rejected and cannot update the paused
        # device's stored communication timestamp.
        assert simulator.pause_node("102")
        time.sleep(0.12)
        before_invalid = _api_last_communication(base_url, token, "E2E-DEV-102")
        invalid = requests.post(
            f"{base_url}/api/gateway/devices/E2E-DEV-102/heartbeat",
            headers={"X-Device-Key": "invalid-test-credential"},
            timeout=3,
        )
        assert invalid.status_code == 401
        assert _api_last_communication(base_url, token, "E2E-DEV-102") == before_invalid
        assert simulator.resume_node("102")

        # Pausing one node takes only it offline while the other remains online;
        # room occupancy remains OCCUPIED throughout the connectivity transition.
        assert simulator.pause_node("101")
        _wait_until(lambda: _database_status(app, "E2E-DEV-101") == "OFFLINE")
        _assert_device_transition(
            _next_event(
                realtime_events,
                "device.status_changed",
                pending=pending_events,
            ),
            "E2E-DEV-101",
            "ONLINE",
            "OFFLINE",
            "HEARTBEAT_TIMEOUT",
        )
        assert _api_status(base_url, token, "E2E-DEV-102") == "ONLINE"
        with app.app_context():
            assert db.session.get(Room, room_ids[0]).occupancy_status == "OCCUPIED"
            offline_history = db.session.query(DeviceStatusLog).filter_by(
                device_id="E2E-DEV-101", new_status="OFFLINE"
            ).count()
            assert offline_history == 1

        assert simulator.resume_node("101")
        _wait_until(lambda: _database_status(app, "E2E-DEV-101") == "ONLINE")
        _assert_device_transition(
            _next_event(
                realtime_events,
                "device.status_changed",
                pending=pending_events,
            ),
            "E2E-DEV-101",
            "OFFLINE",
            "ONLINE",
            "HEARTBEAT",
        )
        assert _api_status(base_url, token, "E2E-DEV-101") == "ONLINE"

        # Stopping the Simulator removes all further device frames; the worker
        # detects both nodes offline without creating repeated transition rows.
        simulator.stop_all(timeout=2)
        _wait_until(lambda: _database_status(app, "E2E-DEV-101") == "OFFLINE")
        _wait_until(lambda: _database_status(app, "E2E-DEV-102") == "OFFLINE")
        assert _api_status(base_url, token, "E2E-DEV-101") == "OFFLINE"
        assert _api_status(base_url, token, "E2E-DEV-102") == "OFFLINE"
        final_offline_events = [
            _next_event(
                realtime_events,
                "device.status_changed",
                pending=pending_events,
            )
            for _ in range(2)
        ]
        assert {
            event["data"]["device_id"] for event in final_offline_events
        } == {"E2E-DEV-101", "E2E-DEV-102"}
        for event in final_offline_events:
            _assert_device_transition(
                event,
                event["data"]["device_id"],
                "ONLINE",
                "OFFLINE",
                "HEARTBEAT_TIMEOUT",
            )
        with app.app_context():
            db.session.expire_all()
            assert db.session.get(Room, room_ids[0]).occupancy_status == "OCCUPIED"
            for device_id in device_keys:
                histories = db.session.query(DeviceStatusLog).filter_by(
                    device_id=device_id
                ).all()
                assert len(histories) == (4 if device_id == "E2E-DEV-101" else 2)
                assert db.session.query(ActivityLog).filter_by(
                    event_type="DEVICE_OFFLINE", device_id=device_id
                ).count() == (2 if device_id == "E2E-DEV-101" else 1)
                offline_log_ids = [
                    entry.device_status_id
                    for entry in histories
                    if entry.new_status == "OFFLINE"
                ]
                assert db.session.query(Notification).filter(
                    Notification.notification_type == "DEVICE_OFFLINE",
                    Notification.source_type == "device_status_log",
                    Notification.source_id.in_(offline_log_ids),
                ).count() == len(offline_log_ids)
            assert db.session.query(OccupancyEvent).filter_by(
                device_id="E2E-DEV-101"
            ).count() == 1

    finally:
        simulator.stop_all(timeout=3)
        if worker is not None:
            stop_reconciliation_worker(app, timeout=3)
        if realtime_client.connected:
            realtime_client.disconnect()
        http_server.shutdown()
        server_thread.join(timeout=3)
        bridge.DEVICES = old_device_map
        bridge.HEARTBEAT_API_URL = old_heartbeat_url
        bridge.OCCUPANCY_API_URL = old_occupancy_url
        bridge.ASSISTANCE_API_URL = old_assistance_url
        bridge.last_occupancy_status = old_occupancy_cache
        bridge.last_assistance_status = old_assistance_cache
        with app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()


def _api_status(base_url, token, device_id):
    response = requests.get(
        f"{base_url}/api/device-monitoring/devices/{device_id}/status",
        headers={"Authorization": f"Bearer {token}"},
        timeout=3,
    )
    assert response.status_code == 200
    return response.json()["current_status"]


def _database_status(app, device_id):
    with app.app_context():
        db.session.expire_all()
        device = db.session.get(RoomDevice, device_id)
        return device.current_status


def _api_last_communication(base_url, token, device_id):
    response = requests.get(
        f"{base_url}/api/device-monitoring/devices/{device_id}/status",
        headers={"Authorization": f"Bearer {token}"},
        timeout=3,
    )
    assert response.status_code == 200
    value = response.json()["last_communication_at"]
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
