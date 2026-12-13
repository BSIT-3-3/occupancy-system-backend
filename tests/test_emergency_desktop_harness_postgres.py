"""Networked desktop simulator acceptance on a disposable PostgreSQL database."""

import json
import os
import queue
import secrets
import socket
import threading
import time

import pytest
import requests
import socketio
from simple_websocket import Client
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from api import register_blueprints
from database import create_app
from simulation import isolation
from simulation.console import run
from simulation.isolation import verify_desktop_isolation


def until(check, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    assert check()


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    url = os.getenv("EM1_HARNESS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("EM1_HARNESS_TEST_POSTGRES_URL is required")
    name = make_url(url).database
    assert name.startswith("em1_sim_test_")
    monkeypatch.setenv("EM1_SIM_POSTGRES_DB", name)
    monkeypatch.setenv("EM1_SIM_POSTGRES_ISOLATED", "1")
    password = secrets.token_urlsafe(24)
    monkeypatch.setenv("EM1_SIM_ADMIN_PASSWORD", password)
    monkeypatch.setenv("EM1_SIM_JWT_SECRET", secrets.token_urlsafe(40))
    monkeypatch.delenv("EM1_SIM_POSTGRES_URL", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    commands = queue.Queue()
    failures = queue.Queue()
    monkeypatch.setattr("builtins.input", lambda _: commands.get(timeout=20))
    port = free_port()
    storage = tmp_path / "nodes"

    def worker(first_start):
        try:
            run(storage, network=True, initialize=first_start, port=port)
        except Exception as error:  # noqa: BLE001 -- propagate thread startup failures
            failures.put(error)

    base = f"http://127.0.0.1:{port}"

    def ready():
        if not failures.empty():
            raise failures.get_nowait()
        try:
            return requests.get(base + "/api/auth/verify", timeout=0.3).status_code == 401
        except requests.RequestException:
            return False

    def launch(first_start):
        thread = threading.Thread(target=worker, args=(first_start,),
                                  name="desktop-harness-test")
        thread.start()
        until(ready)
        return thread

    thread = launch(True)

    def restart():
        nonlocal thread
        commands.put("quit")
        thread.join(timeout=12)
        assert not thread.is_alive()
        if not failures.empty():
            raise failures.get_nowait()
        thread = launch(False)

    try:
        yield base, commands, storage, port, password, restart
    finally:
        commands.put("quit")
        thread.join(timeout=12)
        assert not thread.is_alive()
        if not failures.empty():
            raise failures.get_nowait()


def login(base, password):
    response = requests.post(base + "/api/auth/login", json={
        "username": "sim-desktop-admin", "password": password,
    }, timeout=3)
    assert response.status_code == 200, response.text
    return response.json()


def headers(token, key=None):
    result = {"Authorization": "Bearer " + token}
    if key:
        result["Idempotency-Key"] = key
    return result


def detail(base, token, bid):
    response = requests.get(base + f"/api/admin/em1/broadcasts/{bid}",
                            headers=headers(token), timeout=3)
    assert response.status_code == 200, response.text
    return response.json()


def publish(base, token, rooms, key, **extra):
    return requests.post(base + "/api/admin/em1/simulator/broadcasts",
        json={"message_text": "Evacuate", "target_room_ids": rooms, **extra},
        headers=headers(token, key), timeout=3)


def connect_websocket(base, token):
    client = Client.connect(base.replace("http:", "ws:")
                            + "/socket.io/?EIO=4&transport=websocket")
    assert client.receive(timeout=3).startswith("0{")
    client.send("40" + json.dumps({"access_token": token}))
    assert client.receive(timeout=3).startswith("40{")
    return client


def test_network_login_socket_delivery_and_resolve_all(harness):
    base, commands, _, _, password, restart = harness
    assert requests.post(base + "/api/admin/em1/simulator/broadcasts",
        json={"message_text": "Evacuate", "target_room_ids": [1]}, timeout=3).status_code == 401
    session = login(base, password)
    token = session["access_token"]
    refreshed = requests.post(base + "/api/auth/refresh",
        headers=headers(session["refresh_token"]), timeout=3)
    assert refreshed.status_code == 200
    token = refreshed.json()["access_token"]
    events = queue.Queue()
    try:
        websocket = connect_websocket(base, token)
    except Exception as error:  # noqa: BLE001 -- report handshake failure
        pytest.fail(f"Authenticated WebSocket connection failed: {type(error).__name__}: {error}")
    client = socketio.Client(reconnection=False)
    client.on("emergency.lifecycle_updated", lambda data: events.put(("lifecycle", data)))
    client.on("emergency.broadcast_updated", lambda data: events.put(("delivery", data)))
    try:
        client.connect(base, auth={"access_token": token}, transports=["polling"], wait_timeout=4)
    except socketio.exceptions.ConnectionError as error:
        pytest.fail(f"Socket.IO polling client connection failed: {error}")
    try:
        rooms = requests.get(base + "/api/rooms", headers=headers(token), timeout=3).json()
        assert len(rooms) == 5
        engine = create_engine(os.environ["EM1_HARNESS_TEST_POSTGRES_URL"])
        try:
            with engine.connect() as connection:
                assert connection.scalar(text("SELECT version_num FROM alembic_version")) \
                       == "c9d5e7f1a203"
                assert connection.scalar(text("SELECT count(*) FROM room_device")) == 5
        finally:
            engine.dispose()
        selected = [room["room_id"] for room in rooms if room["room_number"] in ("1", "2")]
        assert len(selected) == 2
        created = publish(base, token, selected, "network-multi")
        assert created.status_code == 201, created.text
        bid = created.json()["broadcast_id"]
        assert publish(base, token, selected, "network-multi").json()["broadcast_id"] == bid
        until(lambda: all(t["delivery_status"] == "ACKNOWLEDGED"
                          for t in detail(base, token, bid)["targets"]))
        listed = requests.get(base + "/api/admin/em1/broadcasts?limit=1&offset=0",
                              headers=headers(token), timeout=3)
        assert listed.status_code == 200
        assert listed.json()["items"][0]["broadcast_id"] == bid
        assert listed.json()["items"][0]["protocol_mode"] == "EM1"
        assert publish(base, token, selected, "conflicting-network").status_code == 409
        assert requests.get(base + "/api/admin/emergency-broadcasts", headers=headers(token),
                            timeout=3).status_code == 404
        resolved = requests.post(base + f"/api/admin/em1/broadcasts/{bid}/resolve-all",
            json={"reason": "Network acceptance"}, headers=headers(token, "network-resolve-all"), timeout=3)
        assert resolved.status_code == 200, resolved.text
        until(lambda: all(t["reservation_state"] == "RELEASED"
                          for t in detail(base, token, bid)["targets"]))
        assert all(t["termination_evidence"] == "STOP_ACK"
                   for t in detail(base, token, bid)["targets"])
        frame = websocket.receive(timeout=3)
        assert frame.startswith("42["), frame
        assert json.loads(frame[2:])[0] in (
            "emergency.broadcast_updated", "emergency.lifecycle_updated")
        assert publish(base, token, selected, "too-long", message_text="x" * 61).status_code == 400
        oversized = requests.post(base + "/api/admin/em1/simulator/broadcasts",
            data=iter([b"{" + b"x" * 1100 + b"}"]),
            headers={**headers(token, "oversized-chunked"), "Content-Type": "application/json",
                     "Transfer-Encoding": "chunked"}, timeout=3)
        assert oversized.status_code == 413, oversized.text

        # The actual HTTP server handles individual desktop termination.
        one = publish(base, token, selected[:1], "individual-resolve")
        assert one.status_code == 201, one.text
        individual_id = one.json()["broadcast_id"]
        target = one.json()["targets"][0]["target_id"]
        until(lambda: detail(base, token, individual_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        assert requests.post(base + f"/api/admin/em1/broadcasts/{individual_id}/targets/{target}/resolve",
            json={"reason": "Individual network test"}, headers=headers(token, "individual-stop"),
            timeout=3).status_code == 200
        until(lambda: detail(base, token, individual_id)["targets"][0]["reservation_state"]
              == "RELEASED")

        three = publish(base, token, [selected[0]], "assistance-button")
        assert three.status_code == 201, three.text
        button_id = three.json()["broadcast_id"]
        button_target = three.json()["targets"][0]["target_id"]
        until(lambda: detail(base, token, button_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        commands.put("button 1")
        time.sleep(0.25)
        assert detail(base, token, button_id)["targets"][0]["reservation_state"] == "UNRESOLVED"
        assert requests.post(
            base + f"/api/admin/em1/broadcasts/{button_id}/targets/{button_target}/resolve",
            json={"reason": "Desktop-only button test"}, headers=headers(token, "button-stop"),
            timeout=3).status_code == 200
        until(lambda: detail(base, token, button_id)["targets"][0]["reservation_state"]
              == "RELEASED")
        assert detail(base, token, button_id)["targets"][0]["termination_evidence"] == "STOP_ACK"

        cancel = publish(base, token, selected[:1], "cancel-network")
        assert cancel.status_code == 201, cancel.text
        cancel_id = cancel.json()["broadcast_id"]
        cancel_target = cancel.json()["targets"][0]["target_id"]
        until(lambda: detail(base, token, cancel_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        response = requests.post(
            base + f"/api/admin/em1/broadcasts/{cancel_id}/targets/{cancel_target}/cancel",
            json={"reason": "Cancel network test"}, headers=headers(token, "cancel-network-stop"),
            timeout=3)
        assert response.status_code == 200, response.text
        until(lambda: detail(base, token, cancel_id)["targets"][0]["reservation_state"]
              == "RELEASED")
        assert detail(base, token, cancel_id)["targets"][0]["final_outcome"] == "CANCELLED"

        # Versioned scheduling and linked correction use the same public
        # contracts that the desktop will call.
        commands.put("offline 2")
        time.sleep(0.2)
        held = publish(base, token, selected[1:], "hold-network")
        assert held.status_code == 201, held.text
        held_id = held.json()["broadcast_id"]
        response = requests.post(base + f"/api/admin/em1/broadcasts/{held_id}/hold",
            json={"reason": "Pause for review", "expected_version": held.json()["version"]},
            headers=headers(token, "hold-network-action"), timeout=3)
        assert response.status_code == 200, response.text
        held_version = detail(base, token, held_id)["version"]
        assert detail(base, token, held_id)["schedule_state"] == "HELD"
        commands.put("online 2")
        response = requests.post(base + f"/api/admin/em1/broadcasts/{held_id}/resume",
            json={"reason": "Continue test", "expected_version": held_version},
            headers=headers(token, "resume-network-action"), timeout=3)
        assert response.status_code == 200, response.text
        until(lambda: detail(base, token, held_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        prepared = requests.post(base + f"/api/admin/em1/broadcasts/{held_id}/prepare-correction",
            json={"reason": "Correct message", "expected_version": detail(base, token, held_id)["version"]},
            headers=headers(token, "prepare-correction-network"), timeout=3)
        assert prepared.status_code == 200, prepared.text
        until(lambda: detail(base, token, held_id)["correction_ready"])
        replacement = publish(base, token, selected[1:], "replacement-network",
                              supersedes_broadcast_id=held_id)
        assert replacement.status_code == 201, replacement.text
        assert replacement.json()["supersedes_broadcast_id"] == held_id
        replacement_id = replacement.json()["broadcast_id"]
        until(lambda: detail(base, token, replacement_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        assert requests.post(base + f"/api/admin/em1/broadcasts/{replacement_id}/resolve-all",
            json={"reason": "Finish correction"}, headers=headers(token, "finish-replacement"),
            timeout=3).status_code == 200
        until(lambda: detail(base, token, replacement_id)["targets"][0]["reservation_state"]
              == "RELEASED")

        listing = requests.get(base + "/api/admin/em1/broadcasts?limit=2&offset=0",
                               headers=headers(token), timeout=3)
        assert listing.status_code == 200, listing.text
        assert listing.json()["total"] >= 2 and listing.json()["has_more"]
        assert requests.get(base + "/api/admin/em1/broadcasts?schedule_state=CLOSED",
                            headers=headers(token), timeout=3).status_code == 200
        assert requests.get(base + "/api/admin/em1/broadcasts?limit=101",
                            headers=headers(token), timeout=3).status_code == 400
        eligibility = requests.get(base + f"/api/admin/em1/rooms/{selected[0]}/eligibility",
                                   headers=headers(token), timeout=3)
        assert eligibility.status_code == 200, eligibility.text

        recovering = publish(base, token, selected[:1], "recover-network")
        assert recovering.status_code == 201, recovering.text
        recovery_id = recovering.json()["broadcast_id"]
        recovery_target = recovering.json()["targets"][0]["target_id"]
        until(lambda: detail(base, token, recovery_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        commands.put("reject-stop 1")
        time.sleep(0.2)
        assert requests.post(
            base + f"/api/admin/em1/broadcasts/{recovery_id}/targets/{recovery_target}/resolve",
            json={"reason": "Exercise recovery"}, headers=headers(token, "recover-resolve"),
            timeout=3).status_code == 200

        def rejected_stop():
            stop = next((c for c in detail(base, token, recovery_id)["targets"][0]["commands"]
                         if c["kind"] == "STOP"), None)
            return stop if stop and stop["state"] == "REJECTED" else None

        rejected = until(rejected_stop)
        assert detail(base, token, recovery_id)["targets"][0]["reservation_state"] == "UNRESOLVED"
        recovery = requests.post(base + f"/api/admin/em1/commands/{rejected['command_id']}/recover",
            json={"reason": "Administrator reviewed signed rejection"},
            headers=headers(token, "recover-stop-action"), timeout=3)
        assert recovery.status_code == 200, recovery.text
        assert requests.post(base + f"/api/admin/em1/commands/{rejected['command_id']}/recover",
            json={"reason": "Administrator reviewed signed rejection"},
            headers=headers(token, "recover-stop-action"), timeout=3).status_code == 200
        until(lambda: detail(base, token, recovery_id)["targets"][0]["reservation_state"]
              == "RELEASED")
        stopped = next(c for c in detail(base, token, recovery_id)["targets"][0]["commands"]
                       if c["kind"] == "STOP")
        assert stopped["command_id"] == rejected["command_id"]
        assert len(stopped["attempts"]) >= 2

        persistent = publish(base, token, selected[:1], "restart-persistence")
        assert persistent.status_code == 201, persistent.text
        persistent_id = persistent.json()["broadcast_id"]
        until(lambda: detail(base, token, persistent_id)["targets"][0]["delivery_status"]
              == "ACKNOWLEDGED")
        client.disconnect()
        websocket.close()
        restart()
        token = login(base, password)["access_token"]
        websocket = connect_websocket(base, token)
        assert detail(base, token, persistent_id)["targets"][0]["reservation_state"] \
               == "UNRESOLVED"
        assert requests.post(base + f"/api/admin/em1/broadcasts/{persistent_id}/resolve-all",
            json={"reason": "Verify restart persistence"},
            headers=headers(token, "resolve-after-restart"), timeout=3).status_code == 200
        until(lambda: detail(base, token, persistent_id)["targets"][0]["reservation_state"]
              == "RELEASED")
        collected = []
        while not events.empty():
            collected.append(events.get_nowait())
        assert any(name == "lifecycle" for name, _ in collected)
        assert any(name == "delivery" for name, _ in collected)
        for _, event in collected:
            assert event["schema_version"] == 1
            assert "access_token" not in str(event) and "radio_key" not in str(event)
    finally:
        client.disconnect()
        if websocket.connected:
            websocket.close()


def test_isolation_rejects_unowned_or_wrong_storage(tmp_path, monkeypatch):
    url = os.getenv("EM1_HARNESS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("EM1_HARNESS_TEST_POSTGRES_URL is required")
    monkeypatch.setenv("EM1_SIM_POSTGRES_DB", make_url(url).database)
    monkeypatch.setenv("EM1_SIM_POSTGRES_ISOLATED", "1")
    monkeypatch.delenv("EM1_SIM_POSTGRES_URL", raising=False)
    with pytest.raises(ValueError, match="ownership marker"):
        verify_desktop_isolation(tmp_path / "unowned")
    monkeypatch.setenv("EM1_SIM_POSTGRES_ISOLATED", "0")
    with pytest.raises(ValueError, match="isolated"):
        verify_desktop_isolation(tmp_path / "unowned")


def test_unsafe_database_config_and_ordinary_server_route(monkeypatch, tmp_path):
    monkeypatch.setenv("EM1_SIM_POSTGRES_ISOLATED", "1")
    monkeypatch.setenv("EM1_SIM_POSTGRES_DB", "em1_sim_test_wrong")
    monkeypatch.setenv("EM1_SIM_POSTGRES_URL", "postgresql://127.0.0.1/elsewhere")
    with pytest.raises(ValueError, match="isolated"):
        verify_desktop_isolation(tmp_path)
    monkeypatch.delenv("EM1_SIM_POSTGRES_URL")
    monkeypatch.setattr(isolation, "dotenv_values", lambda _: {
        "DB_NAME": "em1_sim_test_wrong", "DB_HOST": "127.0.0.1", "DB_PORT": "5432",
        "DB_USER": "test", "DB_PASSWORD": None,
    })
    with pytest.raises(ValueError, match="separate local"):
        verify_desktop_isolation(tmp_path)
    monkeypatch.setattr(isolation, "dotenv_values", lambda _: {
        "DB_NAME": "application", "DB_HOST": "192.0.2.1", "DB_PORT": "5432",
        "DB_USER": "test", "DB_PASSWORD": None,
    })
    with pytest.raises(ValueError, match="separate local"):
        verify_desktop_isolation(tmp_path)

    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://",
                      "JWT_SECRET_KEY": secrets.token_urlsafe(40),
                      "EM1_SIMULATION_API_ENABLED": True})
    register_blueprints(app)
    assert not any(rule.rule == "/api/admin/em1/simulator/broadcasts"
                   for rule in app.url_map.iter_rules())
    assert app.test_client().post("/api/admin/em1/simulator/broadcasts").status_code == 404


def test_occupied_loopback_port_fails_before_provisioning(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        with pytest.raises(OSError):
            run(tmp_path / "unused", network=True, initialize=True,
                port=listener.getsockname()[1])
    assert not (tmp_path / "unused").exists()
