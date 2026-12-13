import time

import pytest
from test_emergency_bridge import LocalApi
from test_emergency_gateway_em1 import KEY
from test_emergency_gateway_em1 import setup_em1 as setup_em1  # noqa: PLC0414

from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    Frame,
    decode_authenticated_frame,
    encode_authenticated_frame,
)
from services.emergency_protocol.serial import (
    encode_frame_envelope,
    parse_serial_envelope,
)
from simulation.emergency import SimulatedGateway, SimulatedNode


def signed(node, opcode, command, token, payload=b""):
    return encode_authenticated_frame(Frame(opcode=opcode, key_id=1, radio_address=node.address,
        command_id=command, freshness_token=token, payload=payload), device_id=node.device_id,
        expected_radio_address=node.address, key_provider=node)


def decoded(node, raw):
    return decode_authenticated_frame(raw, device_id=node.device_id,
        expected_radio_address=node.address, key_provider=node)


def command(node, opcode, identifier, payload):
    request = signed(node, Opcode.CHALLENGE_REQ, identifier, b"request1")
    challenge = decoded(node, node.receive(request)[0])
    return signed(node, opcode, identifier, challenge.freshness_token, payload)


@pytest.fixture
def node(tmp_path):
    return SimulatedNode("SIM1", 1, 1, b"A" * 32, tmp_path / "node.json")


def test_activation_duplicate_busy_and_authenticated_stop(node):
    alert = command(node, Opcode.ALERT, 1, b"Evacuate")
    assert decoded(node, node.receive(alert)[0]).payload == bytes((AckResult.ACTIVATED,))
    assert node.receive(alert)
    busy = command(node, Opcode.ALERT, 2, b"Other")
    assert decoded(node, node.receive(busy)[0]).payload == bytes((AckResult.REJECTED_BUSY,))
    stop = command(node, Opcode.STOP, 3, (1).to_bytes(8, "big"))
    assert decoded(node, node.receive(stop)[0]).payload == bytes((AckResult.STOPPED,))
    assert not node.alarm
    assert node.receive(alert) == []
    assert node.receive(stop)


def test_injected_stop_rejection_preserves_alarm_and_allows_fresh_retry(node):
    node.receive(command(node, Opcode.ALERT, 1, b"A"))
    node.reject_next_stop()
    rejected = command(node, Opcode.STOP, 2, (1).to_bytes(8, "big"))
    assert decoded(node, node.receive(rejected)[0]).payload == bytes((AckResult.REJECTED_BUSY,))
    assert node.alarm and 1 not in node.state["tombstones"]
    retried = command(node, Opcode.STOP, 2, (1).to_bytes(8, "big"))
    assert decoded(node, node.receive(retried)[0]).payload == bytes((AckResult.STOPPED,))
    assert not node.alarm


def test_stop_before_alert_and_old_stop_does_not_stop_new_alert(node):
    delayed = command(node, Opcode.ALERT, 1, b"Old")
    stop = command(node, Opcode.STOP, 2, (1).to_bytes(8, "big"))
    node.receive(stop)
    node.receive(delayed)
    assert not node.alarm
    node.receive(command(node, Opcode.ALERT, 3, b"New"))
    node.receive(command(node, Opcode.STOP, 2, (1).to_bytes(8, "big")))
    assert node.state["active"] == 3


def test_challenge_auth_expiry_and_restart(node):
    now = [0]
    node.clock = lambda: now[0]
    request = signed(node, Opcode.CHALLENGE_REQ, 1, b"request1")
    assert node.receive(request) == node.receive(request)
    alert = command(node, Opcode.ALERT, 1, b"A")
    invalid = bytearray(alert)
    invalid[-1] ^= 1
    assert node.receive(bytes(invalid)) == []
    now[0] = 3
    assert node.receive(alert) == []
    node.receive(command(node, Opcode.ALERT, 1, b"A"))
    restarted = SimulatedNode("SIM1", 1, 1, b"A" * 32, node.path)
    assert restarted.alarm and restarted.state["message"] == "A"
    assert restarted.receive(alert) == []


def test_button_report_persists_retries_and_requires_matching_signed_receipt(node):
    node.receive(command(node, Opcode.ALERT, 1, b"A"))
    assert node.press_button()
    report = node.reports_due()[0]
    assert node.reports_due() == []
    restarted = SimulatedNode("SIM1", 1, 1, b"A" * 32, node.path)
    assert restarted.reports_due() == [report]
    frame = decoded(node, report)
    wrong = signed(node, Opcode.REPORT_RECEIPT, 2, frame.freshness_token, frame.payload)
    restarted.receive(wrong)
    assert restarted.state["pending"]
    receipt = signed(node, Opcode.REPORT_RECEIPT, 1, frame.freshness_token, frame.payload)
    invalid = bytearray(receipt)
    invalid[-1] ^= 1
    restarted.receive(bytes(invalid))
    assert restarted.state["pending"]
    restarted.receive(receipt)
    assert not restarted.state["pending"]
    assert not restarted.alarm


def test_persistence_before_ack_survives_interruption(node):
    alert = command(node, Opcode.ALERT, 1, b"A")
    def interrupt():
        raise RuntimeError("simulated power loss")
    node.after_persist = interrupt
    with pytest.raises(RuntimeError):
        node.receive(alert)
    restarted = SimulatedNode("SIM1", 1, 1, b"A" * 32, node.path)
    assert restarted.state["active"] == 1
    ack = restarted.receive(command(restarted, Opcode.ALERT, 1, b"A"))
    assert decoded(restarted, ack[0]).payload == bytes((AckResult.ACTIVATED,))


def test_gateway_routes_five_nodes_and_offline_faults(tmp_path):
    nodes = [SimulatedNode(f"SIM{i}", i, 1, bytes([i]) * 32,
                          tmp_path / f"{i}.json") for i in range(1, 6)]
    gateway = SimulatedGateway(nodes)
    for node in nodes:
        request = signed(node, Opcode.CHALLENGE_REQ, node.address, b"request1")
        gateway.write(encode_frame_envelope("TX", request))
        response = parse_serial_envelope(gateway.readline())
        assert decoded(node, response.frame).opcode is Opcode.CHALLENGE
    node = nodes[0]
    alert = command(node, Opcode.ALERT, 10, b"A")
    node.online = False
    gateway.write(encode_frame_envelope("TX", alert))
    assert parse_serial_envelope(gateway.readline()).kind == "TX_ERROR"
    assert not node.alarm
    node.online = True
    gateway.drop.add("ALERT")
    gateway.write(encode_frame_envelope("TX", alert))
    assert parse_serial_envelope(gateway.readline()).kind == "TX_DONE"
    assert not node.alarm


def test_actual_bridge_node_and_backend_routes(setup_em1, tmp_path):
    app, _, clock, _, ids = setup_em1
    node = SimulatedNode("EM-GW-1", 1, 1, KEY, tmp_path / "node.json")
    gateway = SimulatedGateway([node])
    api = LocalApi(app)
    runtime = EmergencyBridge(transport=gateway,
        devices=[BridgeDevice("EM-GW-1", "http-key-1", 1)],
        api=GatewayHttpClient("http://isolated.invalid", request=api.request),
        status_handler=lambda _: None, em1_enabled=True, clock=clock)
    runtime.start()
    try:
        deadline = time.monotonic() + 4
        while not node.alarm and time.monotonic() < deadline:
            time.sleep(0.01)
        assert node.state["active"] == ids["alert_id"]
        node.press_button()
        deadline = time.monotonic() + 4
        while node.state["pending"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not node.state["pending"]
        assert any(path.endswith("/emergency-node-events") for _, path in api.completed)
    finally:
        runtime.stop()


def test_gateway_delay_duplicate_and_lost_ack(node):
    now = [0]
    gateway = SimulatedGateway([node], clock=lambda: now[0], delay=1)
    gateway.duplicate = True
    gateway.drop.add("ACK")
    alert = command(node, Opcode.ALERT, 1, b"A")
    gateway.write(encode_frame_envelope("TX", alert))
    assert gateway.readline() == b""
    now[0] = 2
    assert parse_serial_envelope(gateway.readline()).kind == "TX_DONE"
    assert gateway.readline() == b""
    gateway.write(encode_frame_envelope("TX", alert))
    now[0] = 4
    assert parse_serial_envelope(gateway.readline()).kind == "TX_DONE"
    assert gateway.readline() == gateway.readline()
    assert node.state["active"] == 1


def test_console_launch_isolated_and_preserves_legacy_controls(tmp_path, monkeypatch):
    from simulation.console import run
    monkeypatch.setattr("builtins.input", lambda _: "quit")
    run(tmp_path)
    assert (tmp_path / "backend.sqlite").exists()
    assert len(list(tmp_path.glob("node-*.json"))) == 5


def test_console_internal_publication_and_admin_controls(tmp_path, monkeypatch, capsys):
    from simulation.console import run
    commands = iter(("publish 1", "detail 1", "resolve 1 1", "recover 999", "quit"))
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    run(tmp_path)
    output = capsys.readouterr().out
    assert "Broadcast 1" in output
    assert "targets [(1, 'EM-SIM-1')]" in output
    assert "HTTP 200" in output
    assert "HTTP 404" in output


def test_console_rejects_overlapping_publication_without_exiting(tmp_path, monkeypatch,
                                                                  capsys):
    from simulation.console import run
    commands = iter(("publish 1", "publish 1", "status", "quit"))
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    run(tmp_path)
    output = capsys.readouterr().out
    assert "Simulator command rejected:" in output
    assert "EM-SIM-1 online True" in output


def test_bridge_restart_recovers_persistent_report(setup_em1, tmp_path):
    app, _, clock, _, _ids = setup_em1
    node = SimulatedNode("EM-GW-1", 1, 1, KEY, tmp_path / "node.json")
    api = LocalApi(app)
    def start(gateway):
        return EmergencyBridge(transport=gateway,
            devices=[BridgeDevice("EM-GW-1", "http-key-1", 1)],
            api=GatewayHttpClient("http://isolated.invalid", request=api.request),
            status_handler=lambda _: None, em1_enabled=True, clock=clock).start()
    gateway = SimulatedGateway([node])
    first = start(gateway)
    try:
        deadline = time.monotonic() + 4
        while not node.alarm and time.monotonic() < deadline:
            time.sleep(0.01)
        assert node.alarm
    finally:
        first.stop()
    node.press_button()
    restarted = SimulatedNode("EM-GW-1", 1, 1, KEY, node.path)
    second = start(SimulatedGateway([restarted]))
    try:
        deadline = time.monotonic() + 4
        while restarted.state["pending"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not restarted.state["pending"]
    finally:
        second.stop()


def test_lost_ack_retry_keeps_ambiguous_tx_report_unattributed(setup_em1, tmp_path):
    app, _, clock, _, _ids = setup_em1
    node = SimulatedNode("EM-GW-1", 1, 1, KEY, tmp_path / "node.json")
    gateway = SimulatedGateway([node])
    gateway.drop.add("ACK")
    api = LocalApi(app)
    runtime = EmergencyBridge(transport=gateway,
        devices=[BridgeDevice("EM-GW-1", "http-key-1", 1)],
        api=GatewayHttpClient("http://isolated.invalid", request=api.request),
        status_handler=lambda _: None, em1_enabled=True, clock=clock, poll_seconds=30)
    runtime.start()
    try:
        deadline = time.monotonic() + 4
        while not any(p.endswith("/transmissions") for _, p in api.completed) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert node.alarm
        clock.advance(5)
        assert runtime.poll_once("EM-GW-1")
        deadline = time.monotonic() + 4
        while not any(p.endswith("/emergency-command-acks") for _, p in api.completed) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert any(p.endswith("/emergency-command-acks") for _, p in api.completed)
        assert sum(p.endswith("/transmissions") for _, p in api.completed) == 1
        assert node.alarm
    finally:
        runtime.stop()
