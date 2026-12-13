import os
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.engine import make_url

from database import create_app
from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.device_status_log import DeviceStatusLog
from database.models.notification import Notification
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.device.heartbeat import record_heartbeat
from services.device.reconciliation_worker import (
    DeviceReconciliationWorker,
    is_reconciliation_worker_running,
    start_reconciliation_worker,
    stop_reconciliation_worker,
)


@pytest.fixture
def file_app(tmp_path):
    database_path = str(tmp_path / "reconciliation.sqlite").replace("\\", "/")
    database_url = os.getenv("DEVICE_RECONCILIATION_TEST_POSTGRES_URL")
    if database_url is not None:
        parsed = make_url(database_url)
        if (parsed.get_backend_name() != "postgresql"
                or not parsed.database.startswith("phase7832_races")
                or os.getenv("DEVICE_RECONCILIATION_TEST_POSTGRES_ISOLATED") != "1"):
            pytest.fail("Device reconciliation race requires an isolated PostgreSQL database")
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": database_url or "sqlite:///" + database_path,
            "JWT_SECRET_KEY": "test-only-secret-key-material-at-least-32-characters",
            "DEVICE_API_KEY_HASHES": {},
            "RATELIMIT_ENABLED": False,
            "DEVICE_HEARTBEAT_TIMEOUT_SECONDS": 2,
            "DEVICE_RECONCILIATION_INTERVAL_SECONDS": 0.02,
        }
    )
    with app.app_context():
        db.create_all()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


def _add_devices(app):
    now = datetime.now(UTC)
    with app.app_context():
        rooms = [
            Room(
                room_number="RECONCILE-OCCUPIED",
                room_name="Occupied room remains occupied",
                occupancy_status="OCCUPIED",
                is_active=True,
            ),
            Room(
                room_number="RECONCILE-STALE-002",
                room_name="Second stale device room",
                occupancy_status="AVAILABLE",
                is_active=True,
            ),
            Room(
                room_number="RECONCILE-FRESH",
                room_name="Fresh device room",
                occupancy_status="AVAILABLE",
                is_active=True,
            ),
            Room(
                room_number="RECONCILE-UNKNOWN",
                room_name="Unknown device room",
                occupancy_status="AVAILABLE",
                is_active=True,
            ),
        ]
        db.session.add_all(rooms)
        db.session.flush()
        devices = [
            RoomDevice(
                device_id="STALE-001",
                room_id=rooms[0].room_id,
                device_code="STALE-CODE-001",
                registration_status="REGISTERED",
                current_status="ONLINE",
                last_communication_at=now - timedelta(seconds=20),
            ),
            RoomDevice(
                device_id="STALE-002",
                room_id=rooms[1].room_id,
                device_code="STALE-CODE-002",
                registration_status="REGISTERED",
                current_status="ONLINE",
                last_communication_at=now - timedelta(seconds=20),
            ),
            RoomDevice(
                device_id="FRESH-001",
                room_id=rooms[2].room_id,
                device_code="FRESH-CODE-001",
                registration_status="REGISTERED",
                current_status="ONLINE",
                last_communication_at=now,
            ),
            RoomDevice(
                device_id="UNKNOWN-001",
                room_id=rooms[3].room_id,
                device_code="UNKNOWN-CODE-001",
                registration_status="REGISTERED",
                current_status="UNKNOWN",
                last_communication_at=None,
            ),
        ]
        db.session.add_all(devices)
        db.session.commit()
        return rooms[0].room_id


def _wait_until(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate()


def test_worker_automatically_reconciles_only_stale_online_devices(file_app):
    occupied_room_id = _add_devices(file_app)
    worker = start_reconciliation_worker(file_app)
    try:
        assert is_reconciliation_worker_running(file_app)
        _wait_until(
            lambda: _status(file_app, "STALE-001") == "OFFLINE"
            and _status(file_app, "STALE-002") == "OFFLINE"
        )
        with file_app.app_context():
            assert db.session.get(RoomDevice, "FRESH-001").current_status == "ONLINE"
            assert db.session.get(RoomDevice, "UNKNOWN-001").current_status == "UNKNOWN"
            # Connectivity reconciliation must not change room occupancy.
            assert db.session.get(Room, occupied_room_id).occupancy_status == "OCCUPIED"
            assert db.session.query(DeviceStatusLog).filter(
                DeviceStatusLog.new_status == "OFFLINE"
            ).count() == 2
            assert db.session.query(Notification).filter_by(
                notification_type="DEVICE_OFFLINE"
            ).count() == 2
            assert db.session.query(ActivityLog).filter_by(
                event_type="DEVICE_OFFLINE"
            ).count() == 2
    finally:
        assert stop_reconciliation_worker(file_app, timeout=1)
    assert not is_reconciliation_worker_running(file_app)
    assert not worker.is_running


def _status(app, device_id):
    with app.app_context():
        db.session.expire_all()
        return db.session.get(RoomDevice, device_id).current_status


def test_offline_device_recovers_through_existing_heartbeat(file_app):
    _add_devices(file_app)
    worker = start_reconciliation_worker(file_app)
    try:
        _wait_until(lambda: _status(file_app, "STALE-001") == "OFFLINE")
        with file_app.app_context():
            device = record_heartbeat("STALE-001")
            assert device.current_status == "ONLINE"
            assert device.last_communication_at is not None
        _wait_until(lambda: _status(file_app, "STALE-001") == "ONLINE")
        with file_app.app_context():
            logs = db.session.query(DeviceStatusLog).filter_by(
                device_id="STALE-001"
            ).order_by(DeviceStatusLog.device_status_id).all()
            assert [(row.previous_status, row.new_status) for row in logs] == [
                ("ONLINE", "OFFLINE"),
                ("OFFLINE", "ONLINE"),
            ]
    finally:
        stop_reconciliation_worker(file_app, timeout=1)


def test_concurrent_heartbeat_and_reconciliation_leave_fresh_device_online(file_app):
    from services.device.monitoring import reconcile_offline_devices

    if file_app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:"):
        pytest.skip(
            "SQLite does not implement SELECT FOR UPDATE; run this race test "
            "against an isolated PostgreSQL test database."
        )

    _add_devices(file_app)
    barrier = threading.Barrier(3)
    errors = []
    reconciliation_now = datetime.now(UTC)

    def run_heartbeat():
        barrier.wait()
        for attempt in range(3):
            try:
                with file_app.app_context():
                    record_heartbeat("STALE-001")
                return
            except Exception as error:
                if attempt == 2:
                    errors.append(error)
                time.sleep(0.01)

    def run_reconciliation():
        barrier.wait()
        for attempt in range(3):
            try:
                with file_app.app_context():
                    reconcile_offline_devices(2, now=reconciliation_now)
                return
            except Exception as error:
                if attempt == 2:
                    errors.append(error)
                time.sleep(0.01)

    heartbeat_thread = threading.Thread(target=run_heartbeat)
    reconciliation_thread = threading.Thread(target=run_reconciliation)
    heartbeat_thread.start()
    reconciliation_thread.start()
    barrier.wait()
    heartbeat_thread.join(timeout=2)
    reconciliation_thread.join(timeout=2)

    assert not heartbeat_thread.is_alive()
    assert not reconciliation_thread.is_alive()
    assert errors == []
    with file_app.app_context():
        assert db.session.get(RoomDevice, "STALE-001").current_status == "ONLINE"
        # A fresh heartbeat must make a subsequent stale scan a no-op.
        assert reconcile_offline_devices(2, now=datetime.now(UTC)) == 0
        assert db.session.get(RoomDevice, "STALE-001").current_status == "ONLINE"


def test_reconciliation_worker_recovers_after_iteration_failure(file_app, monkeypatch):
    import services.device.reconciliation_worker as worker_module

    attempts = []
    second_attempt = threading.Event()

    def reconcile(_timeout):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("temporary test failure")
        second_attempt.set()
        return 0

    monkeypatch.setattr(worker_module, "reconcile_offline_devices", reconcile)
    worker = start_reconciliation_worker(file_app)
    try:
        assert second_attempt.wait(1)
        assert len(attempts) >= 2
        assert worker.is_running
    finally:
        stop_reconciliation_worker(file_app, timeout=1)


def test_reconciliation_iterations_do_not_overlap(file_app, monkeypatch):
    import services.device.reconciliation_worker as worker_module

    active = 0
    max_active = 0
    lock = threading.Lock()
    reached_second = threading.Event()
    calls = 0

    def reconcile(_timeout):
        nonlocal active, max_active, calls
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls += 1
            if calls >= 2:
                reached_second.set()
        time.sleep(0.04)
        with lock:
            active -= 1
        return 0

    monkeypatch.setattr(worker_module, "reconcile_offline_devices", reconcile)
    worker = start_reconciliation_worker(file_app)
    try:
        assert reached_second.wait(1)
        assert max_active == 1
        assert worker.is_running
    finally:
        stop_reconciliation_worker(file_app, timeout=1)


def test_worker_start_is_idempotent_and_app_factory_does_not_start_it(file_app):
    assert not is_reconciliation_worker_running(file_app)
    first = start_reconciliation_worker(file_app)
    try:
        second = start_reconciliation_worker(file_app)
        assert first is second
        assert first.is_running
    finally:
        stop_reconciliation_worker(file_app, timeout=1)


def test_process_rejects_a_second_app_reconciliation_worker(file_app):
    other_app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "JWT_SECRET_KEY": "test-only-secret-key-material-at-least-32-characters",
            "DEVICE_API_KEY_HASHES": {},
            "RATELIMIT_ENABLED": False,
        }
    )
    worker = start_reconciliation_worker(file_app)
    try:
        with pytest.raises(RuntimeError, match="already running in this process"):
            start_reconciliation_worker(other_app)
        assert worker.is_running
    finally:
        stop_reconciliation_worker(file_app, timeout=1)


def test_worker_shutdown_interrupts_wait_and_joins_thread(file_app):
    file_app.config["DEVICE_RECONCILIATION_INTERVAL_SECONDS"] = 30
    worker = start_reconciliation_worker(file_app)
    thread = worker._thread
    started_at = time.monotonic()
    assert stop_reconciliation_worker(file_app, timeout=1)
    assert time.monotonic() - started_at < 1
    assert not thread.is_alive()


def test_worker_constructor_rejects_non_finite_or_non_positive_interval(file_app):
    for interval in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="positive finite"):
            DeviceReconciliationWorker(file_app, interval_seconds=interval)
