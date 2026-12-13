"""Persistent EM1 nodes and a bounded simulated duplex Gateway."""

import base64
import heapq
import json
import os
import threading
import time
from pathlib import Path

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


class SimulatedNode:
    def __init__(self, device_id, address, key_id, key, storage, *, clock=time.monotonic,
                 challenge_seconds=2, after_persist=None):
        if len(key) != 32 or not 0 < challenge_seconds <= 30:
            raise ValueError("Dummy key must have 32 bytes and challenge lifetime must be 0–30 seconds")
        self.device_id, self.address, self.key_id = device_id, address, key_id
        self._keys = {key_id: key}
        self.path = Path(storage)
        self.clock, self.challenge_seconds = clock, challenge_seconds
        self.after_persist = after_persist or (lambda: None)
        self.lock = threading.RLock()
        self.online = True
        self.occupancy, self.assistance = "AVAILABLE", "NONE"
        self.state = (json.loads(self.path.read_text()) if self.path.exists() else {
            "device_id": device_id, "address": address, "epoch": 0, "active": None,
            "message": None, "commands": {}, "tombstones": [], "pending": {}, "event_seq": 0,
        })
        if self.state["device_id"] != device_id or self.state["address"] != address:
            raise ValueError("Simulator storage belongs to another node")
        self.state["epoch"] += 1
        if self.state["epoch"] >= 2**32:
            raise ValueError("Simulator boot epoch exhausted")
        self._save()
        self.counter = 0
        self.challenges, self.replays = {}, {}
        self.next_report, self.backoff = 0, 1
        self.reject_stop_once = False

    def get_key(self, device_id, key_id):
        return self._keys.get(key_id) if device_id == self.device_id else None

    def install_key(self, key_id, key, *, active=False):
        """Retain historical versions for late receipts and staged rotation proof."""
        if type(key_id) is not int or not 1 <= key_id <= 255 or not isinstance(key, bytes) \
                or len(key) != 32:
            raise ValueError("Invalid simulated radio credential")
        with self.lock:
            prior = self._keys.get(key_id)
            if prior is not None and prior != key:
                raise ValueError("Radio key version changed for existing node")
            self._keys[key_id] = key
            if active:
                self.key_id = key_id

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(self.state, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def _nonce(self):
        self.counter += 1
        return self.state["epoch"].to_bytes(4, "big") + self.counter.to_bytes(4, "big")

    def _encode(self, opcode, command_id, token, payload, *, key_id=None):
        return encode_authenticated_frame(Frame(opcode=opcode, key_id=key_id or self.key_id,
            radio_address=self.address, command_id=command_id, freshness_token=token,
            payload=payload), device_id=self.device_id, expected_radio_address=self.address,
            key_provider=self)

    @property
    def alarm(self):
        return self.state["active"] is not None

    def receive(self, raw):
        with self.lock:
            if not self.online:
                return []
            try:
                frame = decode_authenticated_frame(raw, device_id=self.device_id,
                    expected_radio_address=self.address, key_provider=self)
            except ValueError:
                return []
            now = self.clock()
            if frame.opcode is Opcode.CHALLENGE_REQ:
                identity = (frame.command_id, frame.freshness_token)
                self.challenges = {k: v for k, v in self.challenges.items() if v[1] > now}
                entry = self.challenges.get(identity)
                if entry is None:
                    if len(self.challenges) >= 16:
                        return []
                    entry = (self._nonce(), now + self.challenge_seconds)
                    self.challenges[identity] = entry
                return [self._encode(Opcode.CHALLENGE, frame.command_id, entry[0],
                                     frame.freshness_token, key_id=frame.key_id)]
            if frame.opcode is Opcode.REPORT_RECEIPT:
                for identity, encoded in list(self.state["pending"].items()):
                    report, _ = parse_unverified_frame(base64.b64decode(encoded))
                    if (frame.command_id, frame.freshness_token, frame.payload) == (
                            report.command_id, report.freshness_token, report.payload):
                        del self.state["pending"][identity]
                        self._save()
                return []
            if frame.opcode not in (Opcode.ALERT, Opcode.STOP):
                return []
            # Exact wire retries are safe only in this boot and while the logical
            # ALERT has not subsequently been terminated.
            if raw in self.replays:
                if frame.opcode is Opcode.ALERT and frame.command_id in self.state["tombstones"]:
                    return []
                return [self.replays[raw]]
            match = next((k for k, v in self.challenges.items()
                          if k[0] == frame.command_id and v[0] == frame.freshness_token and v[1] > now), None)
            if match is None:
                return []
            del self.challenges[match]
            command_key = str(frame.command_id)
            identity = [frame.opcode.name, frame.payload.hex()]
            prior = self.state["commands"].get(command_key)
            if prior is not None and prior != identity:
                return []
            if frame.opcode is Opcode.ALERT:
                if (frame.command_id in self.state["tombstones"]
                        or self.state["active"] not in (None, frame.command_id)):
                    result = AckResult.REJECTED_BUSY
                else:
                    self.state["active"] = frame.command_id
                    self.state["message"] = frame.payload.decode("utf-8")
                    result = AckResult.ACTIVATED
            else:
                original = int.from_bytes(frame.payload, "big")
                if self.reject_stop_once:
                    self.reject_stop_once = False
                    result = AckResult.REJECTED_BUSY
                else:
                    if original not in self.state["tombstones"]:
                        self.state["tombstones"].append(original)
                    if self.state["active"] == original:
                        self.state["active"], self.state["message"] = None, None
                    result = AckResult.STOPPED
            self.state["commands"][command_key] = identity
            self._save()
            self.after_persist()
            ack = self._encode(Opcode.ACK, frame.command_id, frame.freshness_token,
                               bytes((result,)), key_id=frame.key_id)
            if len(self.replays) >= 128:
                self.replays.pop(next(iter(self.replays)))
            self.replays[raw] = ack
            return [ack]

    def reject_next_stop(self):
        """Inject one authenticated STOP rejection without terminating an alarm."""
        with self.lock:
            self.reject_stop_once = True

    def press_button(self):
        with self.lock:
            original = self.state["active"]
            if original is None:
                return False
            self.state["event_seq"] += 1
            identity = self.state["epoch"].to_bytes(4, "big") + self.state["event_seq"].to_bytes(4, "big")
            report = self._encode(Opcode.LOCAL_TERMINATED, original, self._nonce(), identity)
            self.state["pending"][identity.hex()] = base64.b64encode(report).decode()
            self.state["tombstones"].append(original)
            self.state["active"], self.state["message"] = None, None
            self._save()
            self.after_persist()
            self.next_report, self.backoff = 0, 1
            return True

    def reports_due(self):
        with self.lock:
            if not self.online or self.clock() < self.next_report or not self.state["pending"]:
                return []
            self.next_report = self.clock() + self.backoff
            self.backoff = min(30, self.backoff * 2)
            return [base64.b64decode(value) for value in self.state["pending"].values()]


class SimulatedGateway:
    """A transport endpoint consumed by EmergencyBridge; no HTTP or database writes."""

    def __init__(self, nodes, *, clock=time.monotonic, delay=0):
        self.nodes = {node.address: node for node in nodes}
        if len(self.nodes) != len(nodes) or len(nodes) > 5:
            raise ValueError("At most five distinct radio addresses are required")
        self.clock, self.delay = clock, delay
        self.lock = threading.RLock()
        self.lines, self.sequence = [], 0
        self.closed = False
        self.drop = set()
        self.duplicate = False
        self.ack_before_tx = False

    def refresh_nodes(self, nodes):
        """Replace routing without discarding queued serial responses or node state."""
        if len(nodes) > 5 or len({node.address for node in nodes}) != len(nodes):
            raise ValueError("At most five distinct simulated radio addresses are supported")
        with self.lock:
            self.nodes = {node.address: node for node in nodes}

    def emit(self, line):
        with self.lock:
            if len(self.lines) >= 128:
                return False
            self.sequence += 1
            heapq.heappush(self.lines, (self.clock() + self.delay, self.sequence, line + b"\n"))
            return True

    def _response(self, raw):
        frame, _ = parse_unverified_frame(raw)
        if frame.opcode.name in self.drop:
            self.drop.remove(frame.opcode.name)
            return
        self.emit(encode_frame_envelope("RX", raw))
        if self.duplicate:
            self.emit(encode_frame_envelope("RX", raw))

    def write(self, data):
        if self.closed:
            raise OSError("Simulated Gateway closed")
        envelope = parse_serial_envelope(data)
        if envelope.kind != "TX":
            raise ValueError("Gateway requires TX envelope")
        frame, _ = parse_unverified_frame(envelope.frame)
        node = self.nodes.get(frame.radio_address)
        # TX reports describe ALERT/STOP transport, never the challenge carrying
        # the same command ID; reports still cannot identify retry attempts.
        command = frame.opcode in (Opcode.ALERT, Opcode.STOP)
        if node is None or not node.online:
            if command:
                self.emit(encode_tx_error(frame.command_id, "NODE_OFFLINE"))
            return len(data)
        if command and not self.ack_before_tx:
            self.emit(encode_tx_done(frame.command_id))
        if frame.opcode.name in self.drop:
            self.drop.remove(frame.opcode.name)
            if command and self.ack_before_tx:
                self.emit(encode_tx_done(frame.command_id))
            return len(data)
        for response in node.receive(envelope.frame):
            self._response(response)
        if command and self.ack_before_tx:
            self.emit(encode_tx_done(frame.command_id))
        return len(data)

    def readline(self):
        with self.lock:
            for node in self.nodes.values():
                for report in node.reports_due():
                    self._response(report)
            if self.lines and self.lines[0][0] <= self.clock():
                return heapq.heappop(self.lines)[2]
        time.sleep(0.01)
        return b""

    def close(self):
        self.closed = True
