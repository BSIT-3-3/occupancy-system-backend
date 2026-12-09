import threading
import time

import pytest

from node_simulator import (
    DEFAULT_TRANSMISSION_INTERVAL_SECONDS,
    TRANSMISSION_INTERVAL_ENV,
    NodeSimulator,
    _configured_interval,
)


class PacketRecorder:
    def __init__(self, delay=0):
        self.packets = []
        self.lock = threading.Lock()
        self.updated = threading.Event()
        self.delay = delay
        self.active_calls = 0
        self.max_active_calls = 0

    def __call__(self, packet):
        with self.lock:
            self.active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self.active_calls)
        try:
            if self.delay:
                time.sleep(self.delay)
            with self.lock:
                self.packets.append(packet)
                self.updated.set()
        finally:
            with self.lock:
                self.active_calls -= 1

    def wait_for_count(self, count, timeout=1):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.packets) >= count:
                    return list(self.packets)
                self.updated.clear()
            self.updated.wait(max(0, deadline - time.monotonic()))
        raise AssertionError(f"Expected {count} packets; received {len(self.packets)}")

    def snapshot(self):
        with self.lock:
            return list(self.packets)


def _make_simulator(*, interval=0.03, delay=0):
    nodes = {
        "101": {"occupancy": "AVAILABLE", "assistance": "NONE", "emergency": "0"},
        "102": {"occupancy": "AVAILABLE", "assistance": "NONE", "emergency": "0"},
    }
    recorder = PacketRecorder(delay=delay)
    simulator = NodeSimulator(nodes, recorder, interval, output=lambda _message: None)
    return simulator, recorder, nodes


def _wait_until(predicate, timeout=1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate()


def test_configurable_interval_defaults_to_thirty_seconds(monkeypatch):
    monkeypatch.delenv(TRANSMISSION_INTERVAL_ENV, raising=False)
    assert _configured_interval() == DEFAULT_TRANSMISSION_INTERVAL_SECONDS == 30

    monkeypatch.setenv(TRANSMISSION_INTERVAL_ENV, "0.25")
    assert _configured_interval() == 0.25

    monkeypatch.setenv(TRANSMISSION_INTERVAL_ENV, "0")
    with pytest.raises(ValueError, match="must be a positive number"):
        _configured_interval()

    monkeypatch.setenv(TRANSMISSION_INTERVAL_ENV, "nan")
    with pytest.raises(ValueError, match="must be a positive number"):
        _configured_interval()


def test_periodic_transmission_repeats_unchanged_status_frames():
    simulator, recorder, _nodes = _make_simulator(interval=0.02)
    try:
        assert simulator.start_node("101")
        packets = recorder.wait_for_count(3)
        assert packets[:3] == [
            "RX|STATUS|101|AVAILABLE|NONE|0",
            "RX|STATUS|101|AVAILABLE|NONE|0",
            "RX|STATUS|101|AVAILABLE|NONE|0",
        ]
    finally:
        simulator.stop_all()


def test_nodes_transmit_independently_and_pause_one_without_stopping_the_other():
    simulator, recorder, _nodes = _make_simulator(interval=0.02)
    try:
        assert simulator.start_node("101")
        assert simulator.start_node("102")
        recorder.wait_for_count(4)
        assert simulator.pause_node("101")
        time.sleep(0.04)  # Allow any already-running 101 frame to finish.
        paused_count = sum("|101|" in packet for packet in recorder.snapshot())
        active_count = sum("|102|" in packet for packet in recorder.snapshot())
        time.sleep(0.07)
        packets = recorder.snapshot()
        assert sum("|101|" in packet for packet in packets) == paused_count
        assert sum("|102|" in packet for packet in packets) > active_count
    finally:
        simulator.stop_all()


def test_paused_state_is_local_until_resume_transmits_current_state():
    simulator, recorder, nodes = _make_simulator(interval=0.02)
    try:
        assert simulator.start_node("101")
        recorder.wait_for_count(1)
        assert simulator.pause_node("101")
        time.sleep(0.03)
        before_update_count = len(recorder.snapshot())
        assert not simulator.update_node("101", "occupancy", "OCCUPIED")
        assert nodes["101"]["occupancy"] == "OCCUPIED"
        time.sleep(0.05)
        assert len(recorder.snapshot()) == before_update_count

        assert simulator.resume_node("101")
        packets = recorder.wait_for_count(before_update_count + 1)
        assert packets[-1] == "RX|STATUS|101|OCCUPIED|NONE|0"
    finally:
        simulator.stop_all()


def test_manual_active_operations_queue_immediate_frames():
    simulator, recorder, _nodes = _make_simulator(interval=1)
    try:
        assert simulator.start_node("101")
        recorder.wait_for_count(1)
        assert simulator.update_node("101", "assistance", "REQUESTED")
        packets = recorder.wait_for_count(2)
        assert packets[-1] == "RX|STATUS|101|AVAILABLE|REQUESTED|0"
        assert simulator.update_node("101", "occupancy", "OCCUPIED")
        packets = recorder.wait_for_count(3)
        assert packets[-1] == "RX|STATUS|101|OCCUPIED|REQUESTED|0"
        assert simulator.request_transmission("101")
        assert len(recorder.wait_for_count(4)) >= 4
    finally:
        simulator.stop_all()


def test_start_does_not_create_duplicate_workers_and_bridge_calls_are_serialized():
    simulator, recorder, _nodes = _make_simulator(interval=0.02, delay=0.005)
    try:
        assert simulator.start_node("101")
        first_worker = simulator._transmissions["101"]["thread"]
        assert not simulator.start_node("101")
        assert simulator._transmissions["101"]["thread"] is first_worker
        assert simulator.start_node("102")

        changes = [
            threading.Thread(
                target=simulator.update_node,
                args=("101", "occupancy", value),
            )
            for value in ("OCCUPIED", "AVAILABLE", "OCCUPIED", "AVAILABLE")
        ]
        for change in changes:
            change.start()
        for change in changes:
            change.join(timeout=1)
            assert not change.is_alive()
        recorder.wait_for_count(3)
        assert recorder.max_active_calls == 1
        assert all(packet.startswith("RX|STATUS|") and len(packet.split("|")) == 6
                   for packet in recorder.snapshot())

        simulator.update_node("101", "occupancy", "AVAILABLE")
        previous_count = len(recorder.snapshot())
        packets = recorder.wait_for_count(previous_count + 1)
        assert packets[-1] == "RX|STATUS|101|AVAILABLE|NONE|0"
    finally:
        simulator.stop_all()


def test_shutdown_stops_and_joins_every_background_worker():
    simulator, recorder, _nodes = _make_simulator(interval=0.02)
    assert simulator.start_all() == ["101", "102"]
    recorder.wait_for_count(2)
    workers = [item["thread"] for item in simulator._transmissions.values()]

    simulator.stop_all(timeout=1)
    stopped_count = len(recorder.snapshot())
    time.sleep(0.05)

    assert all(not worker.is_alive() for worker in workers)
    assert all(simulator.transmission_state(room) == "STOPPED" for room in ("101", "102"))
    assert len(recorder.snapshot()) == stopped_count

