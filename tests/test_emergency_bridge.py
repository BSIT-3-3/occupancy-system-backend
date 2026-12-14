"""Simulator-isolated Bridge integration with a fake duplex serial endpoint."""

import queue
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
import requests
from test_emergency_administration import action, admin_path, enrich
from test_emergency_gateway_em1 import RadioKeys
from test_emergency_gateway_em1 import setup_em1 as setup_em1  # noqa: PLC0414 -- pytest fixture

from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from api.gateway.transport import SerialDuplexTransport
from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyCommandAttempt,
)
from services.emergency_command.publication import publish_em1
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    Frame,
    decode_authenticated_frame,
    encode_authenticated_frame,
    parse_unverified_frame,
)
from services.emergency_protocol.serial import (
    encode_frame_envelope,
    encode_tx_done,
    encode_tx_error,
    parse_serial_envelope,
)


class FakeDuplex:
    def __init__(self):
        self.incoming = queue.Queue()
        self.outgoing = queue.Queue()
        self.closed = False
        self.active_writers = 0
        self.max_writers = 0
        self.lock = threading.Lock()

    def readline(self):
        try:
            return self.incoming.get(timeout=0.05)
        except queue.Empty:
            return b""

    def write(self, data):
        with self.lock:
            self.active_writers += 1
            self.max_writers = max(self.max_writers, self.active_writers)
        time.sleep(0.002)
        self.outgoing.put(data)
        with self.lock:
            self.active_writers -= 1
        return len(data)

    def close(self):
        self.closed = True

    def inject(self, line):
        self.incoming.put(line + b"\n")

    def take(self):
        return parse_serial_envelope(self.outgoing.get(timeout=2))


class Response:
    def __init__(self, flask_response):
        self.status_code = flask_response.status_code
        self.payload = flask_response.json

    def json(self):
        return self.payload


class LocalApi:
    def __init__(self, app):
        self.app = app
        self.fail_get = 0
        self.fail_post = 0
        self.calls = []
        self.completed = []
        self.http_lock = threading.Lock()

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        self.calls.append((method, path))
        if method == "GET" and self.fail_get:
            self.fail_get -= 1
            raise requests.ConnectionError("temporary backend outage")
        if method == "POST" and self.fail_post:
            self.fail_post -= 1
            raise requests.ConnectionError("temporary backend outage")
        with self.http_lock, self.app.test_client() as client:
            response = client.open(path, method=method, query_string=urlsplit(url).query,
                                   headers=kwargs["headers"], json=kwargs.get("json"))
        self.completed.append((method, path))
        return Response(response)


def _bridge(app, clock, *, transport=None, api=None):
    transport = transport or FakeDuplex()
    api = api or LocalApi(app)
    runtime = EmergencyBridge(
        transport=transport,
        devices=[BridgeDevice("EM-GW-1", "http-key-1", 1)],
        api=GatewayHttpClient("http://example.test", request=api.request),
        status_handler=lambda _message: None,
        em1_enabled=True, poll_seconds=30, poll_jitter=0, clock=clock,
        bridge_id="test-bridge",
    )
    return runtime, transport, api


def _signed(frame):
    return encode_authenticated_frame(frame, device_id="EM-GW-1",
                                      expected_radio_address=1, key_provider=RadioKeys())


def _challenge(request, *, nonce=b"node0001"):
    frame = decode_authenticated_frame(request, device_id="EM-GW-1",
                                       expected_radio_address=1, key_provider=RadioKeys())
    assert frame.opcode is Opcode.CHALLENGE_REQ
    return _signed(Frame(opcode=Opcode.CHALLENGE, key_id=1, radio_address=1,
                         command_id=frame.command_id, freshness_token=nonce,
                         payload=frame.freshness_token))


def _ack(command, result):
    frame = decode_authenticated_frame(command, device_id="EM-GW-1",
                                       expected_radio_address=1, key_provider=RadioKeys())
    return _signed(Frame(opcode=Opcode.ACK, key_id=1, radio_address=1,
                         command_id=frame.command_id, freshness_token=frame.freshness_token,
                         payload=bytes((result,))))


def _wait_for(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


def _database_state(app, model, identifier, field):
    with app.app_context():
        db.session.expire_all()
        return getattr(db.session.get(model, identifier), field)


def _send_command(runtime, transport, *, nonce=b"node0001"):
    request = transport.take()
    assert request.kind == "TX"
    transport.inject(encode_frame_envelope("RX", _challenge(request.frame, nonce=nonce)))
    command = transport.take()
    assert command.kind == "TX"
    return command.frame


def test_bridge_alert_stop_reports_and_ack_flow(setup_em1):
    app, client, clock, _, ids = setup_em1
    enrich(app, ids)
    runtime, transport, api = _bridge(app, clock)
    runtime.start()
    try:
        alert = _send_command(runtime, transport)
        parsed = decode_authenticated_frame(alert, device_id="EM-GW-1",
                                             expected_radio_address=1,
                                             key_provider=RadioKeys())
        assert parsed.opcode is Opcode.ALERT
        assert parsed.command_id == ids["alert_id"]
        transport.inject(encode_tx_done(ids["alert_id"]))
        _wait_for(lambda: any(path.endswith("/transmissions")
                              for _, path in api.completed))
        assert _database_state(app, EmergencyCommand, ids["alert_id"],
                               "transmission_state") == "SENT_UNCONFIRMED"
        transport.inject(encode_frame_envelope("RX", _ack(alert, AckResult.ACTIVATED)))
        _wait_for(lambda: sum(path.endswith("/emergency-command-acks")
                              for _, path in api.completed) >= 1)
        assert _database_state(app, EmergencyCommand, ids["alert_id"],
                               "transmission_state") == "ACK_ACTIVATED"
        resolution = action(client, admin_path(ids, "resolve"))
        assert resolution.status_code == 200
        stop_id = next(c["command_id"] for c in resolution.json["targets"][0]["commands"]
                       if c["kind"] == "STOP")
        assert runtime.poll_once("EM-GW-1")
        stop = _send_command(runtime, transport, nonce=b"stop0001")
        assert decode_authenticated_frame(stop, device_id="EM-GW-1",
            expected_radio_address=1, key_provider=RadioKeys()).opcode is Opcode.STOP
        transport.inject(encode_frame_envelope("RX", _ack(stop, AckResult.STOPPED)))
        _wait_for(lambda: sum(path.endswith("/emergency-command-acks")
                              for _, path in api.completed) >= 2)
        assert _database_state(app, EmergencyBroadcastTarget, ids["target_id"],
                               "reservation_state") == "RELEASED"
        assert _database_state(app, EmergencyCommand, stop_id, "transmission_state") == (
            "ACK_STOPPED")
        transport.inject(encode_tx_done(stop_id))
        _wait_for(lambda: any(path.endswith(f"/{stop_id}/transmissions")
                              for _, path in api.calls))
        assert transport.max_writers == 1
        assert any(path.endswith("/transmissions") for _, path in api.calls)
        assert any(path.endswith("/emergency-command-acks") for _, path in api.calls)
        transport.inject(encode_frame_envelope("RX", _ack(alert, AckResult.ACTIVATED)))
        _wait_for(lambda: sum(path.endswith("/emergency-command-acks")
                              for _, path in api.calls) >= 3)
        assert _database_state(app, EmergencyBroadcastTarget, ids["target_id"],
                               "reservation_state") == "RELEASED"
    finally:
        threads = list(runtime.threads)
        runtime.stop()
    assert transport.closed
    assert all(not thread.is_alive() for thread in threads)


def test_two_physical_routes_share_serial_and_keep_acks_independent(setup_em1):
    app, client, clock, provider, first = setup_em1
    enrich(app, first)
    with app.app_context():
        second_broadcast = publish_em1(
            message_text="Second room", target_room_ids=[first["room_ids"][1]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="gateway-test-2",
            key_provider=provider)
        second_target = second_broadcast.targets[0]
        second = {"broadcast_id": second_broadcast.broadcast_id,
                  "target_id": second_target.target_id,
                  "alert_id": second_target.commands[0].command_id}
    transport, api = FakeDuplex(), LocalApi(app)
    runtime = EmergencyBridge(
        transport=transport,
        devices=[BridgeDevice(f"EM-GW-{number}", f"http-key-{number}", number)
                 for number in (1, 2)],
        api=GatewayHttpClient("http://example.test", request=api.request),
        status_handler=lambda _message: None,
        em1_enabled=True, poll_seconds=30, poll_jitter=0, clock=clock,
        bridge_id="two-node-bridge")

    def answer_requests(expected, *, nonce=b"node0001"):
        requests_by_node = {}
        for _ in expected:
            request = transport.take()
            parsed, _ = parse_unverified_frame(request.frame)
            number = parsed.radio_address
            requests_by_node[number] = parsed.command_id
            challenge = encode_authenticated_frame(
                Frame(opcode=Opcode.CHALLENGE, key_id=1, radio_address=number,
                      command_id=parsed.command_id, freshness_token=nonce,
                      payload=parsed.freshness_token),
                device_id=f"EM-GW-{number}", expected_radio_address=number,
                key_provider=RadioKeys())
            transport.inject(encode_frame_envelope("RX", challenge))
        assert set(requests_by_node) == set(expected)
        commands = {}
        for _ in expected:
            try:
                command = transport.take()
            except queue.Empty:
                pytest.fail(f"Missing signed command; routes={requests_by_node} "
                            f"calls={api.completed} claims={runtime.claims}")
            parsed, _ = parse_unverified_frame(command.frame)
            number = parsed.radio_address
            authenticated = decode_authenticated_frame(
                command.frame, device_id=f"EM-GW-{number}",
                expected_radio_address=number, key_provider=RadioKeys())
            assert authenticated.command_id == requests_by_node[number]
            commands[number] = command.frame
        return commands

    def acknowledge(commands, result):
        for number, raw in commands.items():
            parsed, _ = parse_unverified_frame(raw)
            ack = encode_authenticated_frame(
                Frame(opcode=Opcode.ACK, key_id=1, radio_address=number,
                      command_id=parsed.command_id,
                      freshness_token=parsed.freshness_token,
                      payload=bytes((result,))),
                device_id=f"EM-GW-{number}", expected_radio_address=number,
                key_provider=RadioKeys())
            transport.inject(encode_frame_envelope("RX", ack))

    runtime.start()
    try:
        alerts = answer_requests({1, 2})
        assert {number: parse_unverified_frame(raw)[0].opcode
                for number, raw in alerts.items()} == {1: Opcode.ALERT, 2: Opcode.ALERT}
        acknowledge(alerts, AckResult.ACTIVATED)
        _wait_for(lambda: sum(path.endswith("/emergency-command-acks")
                              for _, path in api.completed) >= 2)
        assert _database_state(app, EmergencyCommand, first["alert_id"],
                               "transmission_state") == "ACK_ACTIVATED"
        assert _database_state(app, EmergencyCommand, second["alert_id"],
                               "transmission_state") == "ACK_ACTIVATED"
        assert action(client, f"/api/admin/em1/broadcasts/{first['broadcast_id']}/resolve-all",
                      key="resolve-first").status_code == 200
        assert action(client, admin_path(second, "cancel"),
                      key="cancel-second").status_code == 200
        assert runtime.poll_once("EM-GW-1")
        assert runtime.poll_once("EM-GW-2")
        stops = answer_requests({1, 2}, nonce=b"stop0001")
        assert all(parse_unverified_frame(raw)[0].opcode is Opcode.STOP
                   for raw in stops.values())
        acknowledge(stops, AckResult.STOPPED)
        _wait_for(lambda: sum(path.endswith("/emergency-command-acks")
                              for _, path in api.completed) >= 4)
        assert _database_state(app, EmergencyBroadcastTarget, first["target_id"],
                               "reservation_state") == "RELEASED"
        assert _database_state(app, EmergencyBroadcastTarget, second["target_id"],
                               "reservation_state") == "RELEASED"
        assert transport.max_writers == 1
        assert any("/EM-GW-1/" in path for _, path in api.calls)
        assert any("/EM-GW-2/" in path for _, path in api.calls)
    finally:
        runtime.stop()


def test_unresponsive_node_does_not_block_other_node_delivery(setup_em1):
    app, _, clock, provider, first = setup_em1
    with app.app_context():
        second = publish_em1(
            message_text="Second room", target_room_ids=[first["room_ids"][1]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="gateway-offline-2",
            key_provider=provider)
        second_alert_id = second.targets[0].commands[0].command_id
    transport, api = FakeDuplex(), LocalApi(app)
    runtime = EmergencyBridge(
        transport=transport,
        devices=[BridgeDevice(f"EM-GW-{number}", f"http-key-{number}", number)
                 for number in (1, 2)],
        api=GatewayHttpClient("http://example.test", request=api.request),
        status_handler=lambda _message: None,
        em1_enabled=True, poll_seconds=30, poll_jitter=0, clock=clock,
        bridge_id="offline-node-bridge")
    runtime.start()
    try:
        requests = {}
        for _ in range(2):
            request = transport.take()
            parsed, _ = parse_unverified_frame(request.frame)
            requests[parsed.radio_address] = parsed
        assert set(requests) == {1, 2}
        # Node 1 never answers its radio challenge. Node 2 still gets a permit.
        request = requests[2]
        challenge = encode_authenticated_frame(
            Frame(opcode=Opcode.CHALLENGE, key_id=1, radio_address=2,
                  command_id=request.command_id, freshness_token=b"node0002",
                  payload=request.freshness_token),
            device_id="EM-GW-2", expected_radio_address=2, key_provider=RadioKeys())
        transport.inject(encode_frame_envelope("RX", challenge))
        command = transport.take()
        signed = decode_authenticated_frame(command.frame, device_id="EM-GW-2",
            expected_radio_address=2, key_provider=RadioKeys())
        assert signed.opcode is Opcode.ALERT
        ack = encode_authenticated_frame(
            Frame(opcode=Opcode.ACK, key_id=1, radio_address=2,
                  command_id=signed.command_id, freshness_token=signed.freshness_token,
                  payload=bytes((AckResult.ACTIVATED,))),
            device_id="EM-GW-2", expected_radio_address=2, key_provider=RadioKeys())
        transport.inject(encode_frame_envelope("RX", ack))
        _wait_for(lambda: any(path.endswith("/emergency-command-acks")
                              for _, path in api.completed))
        assert _database_state(app, EmergencyCommand, second_alert_id,
                               "transmission_state") == "ACK_ACTIVATED"
        assert _database_state(app, EmergencyCommand, first["alert_id"],
                               "transmission_state") != "ACK_ACTIVATED"
        assert any("/EM-GW-2/" in path for _, path in api.completed)
    finally:
        runtime.stop()


def test_seven_devices_have_independent_pollers_on_one_transport():
    class EmptyApi:
        def __init__(self):
            self.calls = queue.Queue()

        def call(self, device, method, suffix, *, body=None):
            self.calls.put((device.device_id, method, suffix))
            return 200, {"items": []}

    transport, api = FakeDuplex(), EmptyApi()
    runtime = EmergencyBridge(
        transport=transport,
        devices=[BridgeDevice(f"NODE-{number}", f"http-{number}", number)
                 for number in range(1, 8)],
        api=api, status_handler=lambda _message: None,
        em1_enabled=True, poll_seconds=30, poll_jitter=0)
    runtime.start()
    try:
        assert {api.calls.get(timeout=2)[0] for _ in range(7)} == {
            f"NODE-{number}" for number in range(1, 8)}
        assert len([thread for thread in runtime.threads
                    if thread.name.startswith("em1-bridge-poll-")]) == 7
        assert not transport.closed
    finally:
        runtime.stop()
    assert transport.closed


def test_slow_response_for_one_node_does_not_delay_another_node():
    class EmptyApi:
        def call(self, _device, _method, _suffix, *, body=None):
            return 200, {"items": []}

    transport = FakeDuplex()
    runtime = EmergencyBridge(
        transport=transport,
        devices=[BridgeDevice(f"NODE-{number}", f"http-{number}", number)
                 for number in (1, 2)],
        api=EmptyApi(), status_handler=lambda _message: None,
        em1_enabled=True, poll_seconds=30, poll_jitter=0)
    first_started, release_first, second_finished = (
        threading.Event(), threading.Event(), threading.Event())

    def slow_forward(envelope):
        frame, _ = parse_unverified_frame(envelope.frame)
        if frame.radio_address == 1:
            first_started.set()
            release_first.wait(timeout=2)
        else:
            second_finished.set()
        return True

    runtime._forward = slow_forward
    runtime.start()
    try:
        for number in (1, 2):
            raw = encode_authenticated_frame(
                Frame(opcode=Opcode.ACK, key_id=1, radio_address=number,
                      command_id=number, freshness_token=b"node0001",
                      payload=bytes((AckResult.ACTIVATED,))),
                device_id=f"EM-GW-{number}", expected_radio_address=number,
                key_provider=RadioKeys())
            transport.inject(encode_frame_envelope("RX", raw))
        assert first_started.wait(timeout=1)
        assert second_finished.wait(timeout=1)
    finally:
        release_first.set()
        runtime.stop()


def test_signed_permit_uses_server_remaining_time_across_clock_skew(setup_em1):
    app, _, clock, _, ids = setup_em1
    runtime, _transport, _ = _bridge(app, clock)
    assert runtime.poll_once("EM-GW-1")
    request = runtime.write_queue.get_nowait()[2]
    challenge = _challenge(parse_serial_envelope(request.line).frame)
    runtime.clock = lambda: clock() + timedelta(seconds=15)
    assert runtime._forward(parse_serial_envelope(encode_frame_envelope("RX", challenge)))
    job = runtime.write_queue.get_nowait()[2]
    assert job.attempt.command_id == ids["alert_id"]
    assert job.deadline > runtime.clock()
    runtime.stop()


def test_bridge_drops_obsolete_local_termination_report(setup_em1):
    app, _, clock, _, ids = setup_em1
    runtime, transport, api = _bridge(app, clock)
    runtime.start()
    try:
        _send_command(runtime, transport)
        physical = _signed(Frame(opcode=Opcode.LOCAL_TERMINATED, key_id=1,
            radio_address=1, command_id=ids["alert_id"], freshness_token=b"report01",
            payload=(1).to_bytes(4, "big") + (1).to_bytes(4, "big")))
        line = encode_frame_envelope("RX", physical)
        transport.inject(line)
        transport.inject(line)
        _wait_for(lambda: transport.incoming.empty())
        assert not any(path.endswith("/emergency-node-events") for _, path in api.calls)
        assert _database_state(app, EmergencyBroadcastTarget, ids["target_id"],
                               "reservation_state") == "UNRESOLVED"
    finally:
        runtime.stop()


def test_bridge_tx_error_then_late_ack_is_forwarded(setup_em1):
    app, _, clock, _, ids = setup_em1
    runtime, transport, api = _bridge(app, clock)
    runtime.start()
    try:
        alert = _send_command(runtime, transport)
        transport.inject(encode_tx_error(ids["alert_id"], "RADIO_TIMEOUT"))
        _wait_for(lambda: any(path.endswith("/transmissions")
                              for _, path in api.completed))
        assert _database_state(app, EmergencyCommand, ids["alert_id"],
                               "transmission_state") == "RETRY_READY"
        transport.inject(encode_frame_envelope("RX", _ack(alert, AckResult.ACTIVATED)))
        _wait_for(lambda: any(path.endswith("/emergency-command-acks")
                              for _, path in api.completed))
        assert _database_state(app, EmergencyCommand, ids["alert_id"],
                               "transmission_state") == "ACK_ACTIVATED"
        with app.app_context():
            attempt = db.session.query(EmergencyCommandAttempt).filter_by(
                command_id=ids["alert_id"]).one()
            assert attempt.transmission_result == "ERROR"
            assert attempt.ack_result == "ACTIVATED"
    finally:
        runtime.stop()


def test_bridge_poll_failure_stale_claim_and_restart(setup_em1):
    app, _, clock, _, ids = setup_em1
    api = LocalApi(app)
    api.fail_get = 1
    runtime, transport, _ = _bridge(app, clock, api=api)
    assert runtime.poll_once("EM-GW-1") is False
    assert runtime.poll_once("EM-GW-1") is True
    request = runtime.write_queue.get_nowait()[2]
    challenge = _challenge(parse_serial_envelope(request.line).frame)
    invalid = bytearray(challenge)
    invalid[-1] ^= 1
    runtime._forward(parse_serial_envelope(encode_frame_envelope("RX", bytes(invalid))))
    assert runtime.claims["EM-GW-1"].command_id == ids["alert_id"]
    clock.advance(31)
    runtime._forward(parse_serial_envelope(encode_frame_envelope("RX", challenge)))
    assert sum(path.endswith("authorize-send") for _, path in api.calls) == 1
    runtime.stop()
    restarted, fresh_transport, _ = _bridge(app, clock)
    assert restarted.poll_once("EM-GW-1") is True
    assert restarted.claims["EM-GW-1"].generation > 1
    assert restarted.claims["EM-GW-1"].command_id == ids["alert_id"]
    restarted.stop()
    assert transport.closed and fresh_transport.closed


def test_bridge_scheduler_stop_priority_and_expired_permit():
    transport = FakeDuplex()
    runtime = EmergencyBridge(transport=transport, devices=[], api=None,
                              status_handler=lambda _message: None, em1_enabled=True)
    alert = _signed(Frame(opcode=Opcode.ALERT, key_id=1, radio_address=1,
                          command_id=10, freshness_token=b"alert001", payload=b"A"))
    stop = _signed(Frame(opcode=Opcode.STOP, key_id=1, radio_address=1,
                         command_id=11, freshness_token=b"stop0001",
                         payload=(10).to_bytes(8, "big")))
    runtime._enqueue_frame(alert, priority=2)
    runtime._enqueue_frame(stop, priority=0)
    runtime._enqueue_frame(alert, priority=2, deadline=datetime.now(UTC) - timedelta(seconds=1))
    runtime.start()
    try:
        assert decode_authenticated_frame(transport.take().frame, device_id="EM-GW-1",
            expected_radio_address=1, key_provider=RadioKeys()).opcode is Opcode.STOP
        assert decode_authenticated_frame(transport.take().frame, device_id="EM-GW-1",
            expected_radio_address=1, key_provider=RadioKeys()).opcode is Opcode.ALERT
        _wait_for(lambda: runtime.write_queue.empty())
        assert transport.outgoing.empty()
        assert transport.max_writers == 1
    finally:
        runtime.stop()


def test_stop_displaces_alert_when_writer_queue_is_full():
    runtime = EmergencyBridge(transport=FakeDuplex(), devices=[], api=None,
                              status_handler=lambda _message: None, em1_enabled=True)
    alert = _signed(Frame(opcode=Opcode.ALERT, key_id=1, radio_address=1,
                          command_id=10, freshness_token=b"alert001", payload=b"A"))
    stop = _signed(Frame(opcode=Opcode.STOP, key_id=1, radio_address=1,
                         command_id=11, freshness_token=b"stop0001",
                         payload=(10).to_bytes(8, "big")))
    assert all(runtime._enqueue_frame(alert, priority=2) for _ in range(16))
    assert runtime.write_queue.qsize() == 16
    assert runtime._enqueue_frame(stop, priority=0)
    assert runtime.write_queue.qsize() == 16
    first = runtime.write_queue.get_nowait()[2]
    assert decode_authenticated_frame(parse_serial_envelope(first.line).frame,
        device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys()).opcode is Opcode.STOP
    runtime.stop()


def test_bridge_legacy_status_is_dispatched_while_emergency_http_waits():
    transport = FakeDuplex()
    statuses = []
    runtime = EmergencyBridge(transport=transport, devices=[], api=None,
                              status_handler=statuses.append, em1_enabled=False)
    runtime.start()
    try:
        transport.inject(b"RX|STATUS|101|OCCUPIED|REQUESTED|0")
        _wait_for(lambda: statuses == ["RX|STATUS|101|OCCUPIED|REQUESTED|0"])
    finally:
        runtime.stop()


def test_bridge_retries_response_forwarding_after_backend_outage(setup_em1):
    app, _, clock, _, ids = setup_em1
    api = LocalApi(app)
    runtime, transport, _ = _bridge(app, clock, api=api)
    runtime.start()
    try:
        request = transport.take()
        api.fail_post = 1
        transport.inject(encode_frame_envelope("RX", _challenge(request.frame)))
        command = transport.take()
        frame = decode_authenticated_frame(command.frame, device_id="EM-GW-1",
            expected_radio_address=1, key_provider=RadioKeys())
        assert frame.opcode is Opcode.ALERT
        assert sum(path.endswith("/authorize-send") for _, path in api.calls) == 2
        assert _database_state(app, EmergencyCommand, ids["alert_id"],
                               "transmission_state") == "PERMITTED"
    finally:
        runtime.stop()


def test_bridge_rejects_overlapping_polls_and_physical_em1(setup_em1):
    app, _, clock, _, _ids = setup_em1
    runtime, _, api = _bridge(app, clock)
    entered = threading.Event()
    release = threading.Event()
    actual_request = api.request

    def blocked_request(method, url, **kwargs):
        if method == "GET":
            entered.set()
            assert release.wait(2)
        return actual_request(method, url, **kwargs)

    runtime.api.request = blocked_request
    first = threading.Thread(target=runtime.poll_once, args=("EM-GW-1",))
    first.start()
    assert entered.wait(2)
    assert runtime.poll_once("EM-GW-1") is False
    release.set()
    first.join(timeout=2)
    assert not first.is_alive()
    assert sum(method == "GET" for method, _ in api.calls) == 1
    runtime.stop()
    physical_adapter = object.__new__(SerialDuplexTransport)
    with pytest.raises(ValueError, match="Physical EM1 transport is disabled"):
        EmergencyBridge(transport=physical_adapter, devices=[], api=None,
                        status_handler=lambda _message: None, em1_enabled=True)
    permitted = EmergencyBridge(transport=physical_adapter, devices=[], api=None,
                                status_handler=lambda _message: None, em1_enabled=True,
                                physical_test_enabled=True)
    assert permitted.em1_enabled is True
