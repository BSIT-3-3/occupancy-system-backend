"""EM1 coordination for the simulator and explicitly gated physical tests."""

import base64
import hashlib
import heapq
import itertools
import logging
import queue
import random
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote
from uuid import uuid4

import requests

from api.gateway.transport import SerialDuplexTransport
from services.emergency_protocol.constants import Opcode
from services.emergency_protocol.frames import FrameError, parse_unverified_frame
from services.emergency_protocol.serial import (
    SerialEnvelopeError,
    encode_frame_envelope,
    parse_serial_envelope,
)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BridgeDevice:
    device_id: str
    device_key: str
    radio_address: int


@dataclass(frozen=True)
class Claim:
    device_id: str
    command_id: int
    kind: str
    token: str
    generation: int
    deadline: datetime


@dataclass(frozen=True)
class Attempt:
    device_id: str
    command_id: int
    attempt_id: int
    generation: int
    frame_sha256: str


@dataclass(frozen=True)
class WriteJob:
    priority: int
    line: bytes
    deadline: datetime | None = None
    attempt: Attempt | None = None


class GatewayHttpClient:
    """Small device-scoped adapter. Never logs HTTP credentials or frames."""

    def __init__(self, base_url: str, *, request=requests.request, timeout=5):
        self.base_url = base_url.rstrip("/")
        self.request = request
        self.timeout = timeout
        self._last_status = {}

    def call(self, device: BridgeDevice, method: str, suffix: str, *, body=None):
        path = quote(device.device_id, safe="")
        url = f"{self.base_url}/api/gateway/devices/{path}/{suffix}"
        kwargs = {"headers": {"X-Device-Key": device.device_key}, "timeout": self.timeout}
        if body is not None:
            kwargs["json"] = body
        try:
            response = self.request(method, url, **kwargs)
            if "emergency-commands" in suffix or "emergency-command-acks" in suffix:
                key = (device.device_id, method, suffix.split("?")[0].rsplit("/", 1)[-1])
                if self._last_status.get(key) != response.status_code:
                    _logger.info("EM1 gateway HTTP device=%s method=%s stage=%s status=%d",
                                 device.device_id, method, key[2], response.status_code)
                    self._last_status[key] = response.status_code
            if response.status_code == 429 or response.status_code >= 500:
                return None, {}
            payload = response.json()
            return response.status_code, payload if isinstance(payload, dict) else {}
        except (requests.RequestException, ValueError, TypeError):
            _logger.warning("EM1 gateway HTTP unavailable device=%s method=%s",
                            device.device_id, method)
            return None, {}


def _deadline(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


class EmergencyBridge:
    """Bounded workers around one duplex transport; never signs radio frames."""

    def __init__(self, *, transport, devices, api, status_handler,
                 em1_enabled=False, poll_seconds=2, poll_jitter=0.1,
                 clock=None, random_source=None, bridge_id=None,
                 physical_test_enabled=False):
        if (em1_enabled and isinstance(transport, SerialDuplexTransport)
                and physical_test_enabled is not True):
            raise ValueError("Physical EM1 transport is disabled")
        if not 0.1 <= poll_seconds <= 60 or not 0 <= poll_jitter <= 0.5:
            raise ValueError("Invalid bounded EM1 poll configuration")
        if len(devices) > 5:
            raise ValueError("EM1 prototype supports at most five provisioned devices")
        self.transport = transport
        self.api = api
        self.status_handler = status_handler
        self.em1_enabled = em1_enabled
        self.poll_seconds = poll_seconds
        self.poll_jitter = poll_jitter
        self.clock = clock or (lambda: datetime.now(UTC))
        self.random = random_source or random.Random()
        self.bridge_id = bridge_id or "bridge-" + uuid4().hex[:16]
        self.devices = {device.device_id: device for device in devices}
        self.by_address = {device.radio_address: device for device in devices}
        if em1_enabled and (len(self.devices) != len(devices)
                            or len(self.by_address) != len(devices)
                            or any(not d.device_key or not 1 <= d.radio_address <= 65534
                                   for d in devices)):
            raise ValueError("EM1 devices require distinct IDs, addresses and HTTP keys")
        self.stop_event = threading.Event()
        self.status_queue = queue.Queue(maxsize=32)
        self.response_queue = queue.Queue(maxsize=64)
        self.device_response_queues = {
            device_id: queue.Queue(maxsize=16) for device_id in self.devices
        }
        self.write_queue = queue.PriorityQueue(maxsize=16)
        self.counter = itertools.count()
        self.lock = threading.RLock()
        self.poll_locks = {device_id: threading.Lock() for device_id in self.devices}
        self.poll_generation = {device_id: 0 for device_id in self.devices}
        self.claims = {}
        # A command-only TX_DONE cannot distinguish two attempts. Once its
        # generation exceeds one, never attribute a TX report to an attempt.
        self.reports = OrderedDict()
        self.threads = []
        self._last_firmware_diag = 0.0

    def start(self):
        if self.stop_event.is_set():
            raise RuntimeError("A stopped Bridge runtime cannot be restarted")
        if self.threads:
            return self
        tasks = [("reader", self._read_loop), ("writer", self._write_loop),
                 ("status", self._status_loop)]
        if self.em1_enabled:
            tasks.append(("responses", self._response_loop))
            tasks.extend((f"response-{device_id}",
                          lambda d=device_id, q=work_queue: self._device_response_loop(d, q))
                         for device_id, work_queue in self.device_response_queues.items())
            tasks.extend((f"poll-{device.device_id}",
                          lambda d=device: self._poll_loop(d)) for device in self.devices.values())
        for name, work in tasks:
            thread = threading.Thread(target=work, name=f"em1-bridge-{name}", daemon=True)
            self.threads.append(thread)
            thread.start()
        return self

    def refresh_devices(self, devices):
        """Atomically replace active routing and start workers for new nodes."""
        if len(devices) > 5 or len({d.device_id for d in devices}) != len(devices) \
                or len({d.radio_address for d in devices}) != len(devices):
            raise ValueError("At most five distinct provisioned devices are supported")
        if any(not d.device_key or not 1 <= d.radio_address <= 65534 for d in devices):
            raise ValueError("Dynamic devices require valid routing and HTTP credentials")
        new_devices = {device.device_id: device for device in devices}
        with self.lock:
            for device_id, old in self.devices.items():
                fresh = new_devices.get(device_id)
                if fresh is not None and fresh.radio_address != old.radio_address:
                    raise ValueError("Existing radio address changed during Bridge refresh")
            additions = [device for device in devices if device.device_id not in self.devices]
            removals = set(self.devices) - set(new_devices)
            self.devices = new_devices
            self.by_address = {device.radio_address: device for device in devices}
            for device_id in removals:
                self.poll_generation[device_id] = self.poll_generation.get(device_id, 0) + 1
                self.device_response_queues.pop(device_id, None)
            for device in additions:
                self.poll_locks[device.device_id] = threading.Lock()
                self.poll_generation[device.device_id] = self.poll_generation.get(device.device_id, 0) + 1
                self.device_response_queues[device.device_id] = queue.Queue(maxsize=16)
            for device_id in list(self.claims):
                if device_id not in new_devices:
                    del self.claims[device_id]
            if self.threads and not self.stop_event.is_set() and self.em1_enabled:
                for device in additions:
                    response_queue = self.device_response_queues[device.device_id]
                    thread = threading.Thread(target=self._device_response_loop,
                        args=(device.device_id, response_queue),
                        name=f"em1-bridge-response-{device.device_id}", daemon=True)
                    self.threads.append(thread)
                    thread.start()
                    thread = threading.Thread(target=self._poll_loop,
                        args=(device,), name=f"em1-bridge-poll-{device.device_id}", daemon=True)
                    self.threads.append(thread)
                    thread.start()

    def stop(self):
        self.stop_event.set()
        try:
            self.transport.close()
        except (OSError, ValueError):
            _logger.warning("Bridge transport close failed")
        deadline = time.monotonic() + 16
        for thread in self.threads:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0, deadline - time.monotonic()))
                if thread.is_alive():
                    _logger.warning("Bridge worker did not stop: %s", thread.name)
        self.threads.clear()
        with self.lock:
            self.claims.clear()
            self.reports.clear()

    def _read_loop(self):
        while not self.stop_event.is_set():
            try:
                line = self.transport.readline()
            except (OSError, ValueError):
                self.stop_event.set()
                break
            if line:
                self.handle_line(line)
            else:
                self.stop_event.wait(0.01)

    def handle_line(self, line: bytes):
        """Reader-only dispatch: no HTTP work and no raw-frame logging."""
        if not isinstance(line, bytes) or len(line) > 162:
            return
        value = line.rstrip(b"\r\n")
        if value.startswith(b"DIAG|"):
            if (value in (b"DIAG|TX_INVALID", b"DIAG|RX_INVALID_STATUS")
                    and time.monotonic() - self._last_firmware_diag >= 10):
                self._last_firmware_diag = time.monotonic()
                _logger.warning("Gateway firmware: %s", value.decode("ascii"))
            return
        if value.startswith(b"RX|STATUS|"):
            try:
                self.status_queue.put_nowait(value.decode("ascii"))
            except (UnicodeError, queue.Full):
                pass
            return
        if not self.em1_enabled:
            return
        try:
            envelope = parse_serial_envelope(line)
        except SerialEnvelopeError:
            return
        if envelope.kind not in ("RX", "TX_DONE", "TX_ERROR"):
            return
        try:
            self.response_queue.put_nowait(envelope)
        except queue.Full:
            pass

    def _status_loop(self):
        while not self.stop_event.is_set():
            try:
                value = self.status_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.status_handler(value)
            except Exception as error:  # noqa: BLE001 -- isolate status forwarding failures
                # A failed occupancy or assistance HTTP operation must not stop reads.
                _logger.warning("Legacy status handler failed: %s", type(error).__name__)
                continue

    def _poll_loop(self, device):
        with self.lock:
            generation = self.poll_generation.get(device.device_id)
        while not self.stop_event.is_set():
            with self.lock:
                if (device.device_id not in self.devices
                        or self.poll_generation.get(device.device_id) != generation):
                    return
            self.poll_once(device.device_id)
            interval = self.poll_seconds * (1 + self.random.uniform(
                -self.poll_jitter, self.poll_jitter))
            self.stop_event.wait(interval)

    def poll_once(self, device_id):
        """One device worker calls this serially; STOP can replace an ALERT claim."""
        if not self.em1_enabled or self.stop_event.is_set():
            return False
        poll_lock = self.poll_locks.get(device_id)
        if poll_lock is None:
            return False
        if not poll_lock.acquire(blocking=False):
            return False
        try:
            return self._poll_locked(device_id)
        finally:
            poll_lock.release()

    def _poll_locked(self, device_id):
        device = self.devices.get(device_id)
        if device is None:
            return False
        status, payload = self.api.call(device, "GET", "emergency-commands/available?limit=5")
        if status != 200 or not isinstance(payload.get("items"), list):
            return False
        items = [item for item in payload["items"][:5]
                 if isinstance(item, dict) and item.get("kind") in ("STOP", "ALERT")
                 and type(item.get("command_id")) is int
                 and type(item.get("claim_generation")) is int]
        items.sort(key=lambda item: item["kind"] != "STOP")
        with self.lock:
            active = self.claims.get(device_id)
            if active and active.deadline <= self.clock():
                self.claims.pop(device_id, None)
                active = None
        if active:
            items = [item for item in items if item["kind"] == "STOP"
                     and item["command_id"] != active.command_id]
        if not items:
            return False
        item = items[0]
        command_id = item["command_id"]
        status, claimed = self.api.call(device, "POST",
            f"emergency-commands/{command_id}/claim", body={
                "bridge_id": self.bridge_id, "request_id": uuid4().hex,
                "expected_generation": item["claim_generation"],
            })
        if status != 200:
            return False
        deadline = _deadline(claimed.get("lease_expires_at"))
        try:
            frame = base64.b64decode(claimed["challenge_request_frame_b64"], validate=True)
            parsed, _ = parse_unverified_frame(frame)
        except (KeyError, ValueError, FrameError):
            return False
        if (deadline is None or deadline <= self.clock()
                or parsed.opcode is not Opcode.CHALLENGE_REQ
                or parsed.command_id != command_id
                or parsed.radio_address != device.radio_address
                or claimed.get("command_id") != command_id
                or claimed.get("kind") != item["kind"]
                or type(claimed.get("claim_generation")) is not int
                or not isinstance(claimed.get("claim_token"), str)):
            return False
        claim = Claim(device_id, command_id, item["kind"], claimed["claim_token"],
                      claimed["claim_generation"], deadline)
        with self.lock:
            self.claims[device_id] = claim
        return self._enqueue_frame(frame, priority=0 if claim.kind == "STOP" else 2,
                                   deadline=deadline)

    def _enqueue_frame(self, frame, *, priority, deadline=None, attempt=None):
        try:
            line = encode_frame_envelope("TX", frame) + b"\n"
            item = (priority, next(self.counter), WriteJob(priority, line, deadline, attempt))
            try:
                self.write_queue.put_nowait(item)
            except queue.Full:
                # A pending STOP or signed receipt can displace one lower
                # priority ALERT; the queue never grows beyond its bound.
                if priority != 0:
                    return False
                with self.write_queue.mutex:
                    worst = max(self.write_queue.queue)
                    if worst[0] <= priority:
                        return False
                    self.write_queue.queue.remove(worst)
                    heapq.heapify(self.write_queue.queue)
                    heapq.heappush(self.write_queue.queue, item)
                    self.write_queue.not_empty.notify()
            return True
        except SerialEnvelopeError:
            return False

    def _write_loop(self):
        while not self.stop_event.is_set():
            try:
                _, _, job = self.write_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if job.deadline and self.clock() >= job.deadline:
                _logger.warning("EM1 serial job expired before write command=%s",
                                job.attempt.command_id if job.attempt else "challenge")
                continue
            if job.attempt:
                with self.lock:
                    if job.attempt.generation == 1:
                        self.reports[job.attempt.command_id] = job.attempt
                    else:
                        self.reports[job.attempt.command_id] = None
                    self.reports.move_to_end(job.attempt.command_id)
                    if len(self.reports) > 128:
                        self.reports.popitem(last=False)
            try:
                written = self.transport.write(job.line)
                if written != len(job.line):
                    raise OSError("Partial serial write")
                if job.attempt:
                    _logger.info("EM1 serial frame written device=%s command=%d attempt=%d",
                                 job.attempt.device_id, job.attempt.command_id,
                                 job.attempt.attempt_id)
            except (OSError, ValueError):
                _logger.error("EM1 serial write failed; stopping Bridge workers")
                self.stop_event.set()
                break

    def _response_loop(self):
        """Route serial responses promptly; HTTP forwarding stays device-scoped."""
        while not self.stop_event.is_set():
            try:
                envelope = self.response_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if envelope.kind in ("TX_DONE", "TX_ERROR"):
                with self.lock:
                    attempt = self.reports.get(envelope.command_id)
                    device_id = attempt.device_id if attempt is not None else None
                if device_id is None:
                    self._forward_tx(envelope)
                    continue
            else:
                try:
                    frame, _ = parse_unverified_frame(envelope.frame)
                except FrameError:
                    continue
                with self.lock:
                    device = self.by_address.get(frame.radio_address)
                    device_id = device.device_id if device is not None else None
            with self.lock:
                work_queue = self.device_response_queues.get(device_id)
            if work_queue is not None:
                try:
                    work_queue.put_nowait(envelope)
                except queue.Full:
                    _logger.warning("EM1 response queue full device=%s", device_id)

    def _device_response_loop(self, device_id, work_queue):
        while not self.stop_event.is_set():
            with self.lock:
                if self.device_response_queues.get(device_id) is not work_queue:
                    return
            try:
                envelope = work_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                delivered = self._forward(envelope)
            except Exception as error:  # noqa: BLE001 -- isolate serial reader from response bugs
                _logger.warning("EM1 response forwarding failed device=%s error=%s",
                                device_id, type(error).__name__)
                delivered = False
            if not delivered and not self.stop_event.wait(1):
                try:
                    work_queue.put_nowait(envelope)
                except queue.Full:
                    pass

    def _forward(self, envelope):
        if envelope.kind in ("TX_DONE", "TX_ERROR"):
            return self._forward_tx(envelope)
        try:
            frame, _ = parse_unverified_frame(envelope.frame)
        except FrameError:
            return True
        device = self.by_address.get(frame.radio_address)
        if device is None:
            return True
        if frame.opcode is Opcode.CHALLENGE:
            return self._forward_challenge(device, frame, envelope.frame)
        if frame.opcode is Opcode.ACK:
            suffix = "emergency-command-acks"
        elif frame.opcode is Opcode.LOCAL_TERMINATED:
            return True  # Obsolete node-side termination is never forwarded.
        else:
            return True
        status, _payload = self.api.call(device, "POST", suffix,
            body={"frame_b64": base64.b64encode(envelope.frame).decode("ascii")})
        return status is not None

    def _forward_challenge(self, device, frame, raw):
        with self.lock:
            claim = self.claims.get(device.device_id)
        if claim is None or claim.command_id != frame.command_id or claim.deadline <= self.clock():
            return True
        started = time.monotonic()
        status, payload = self.api.call(device, "POST",
            f"emergency-commands/{frame.command_id}/authorize-send", body={
                "claim_token": claim.token, "claim_generation": claim.generation,
                "challenge_frame_b64": base64.b64encode(raw).decode("ascii"),
            })
        if status is None:
            return False
        if status != 200:
            if status in (403, 404, 409):
                with self.lock:
                    if self.claims.get(device.device_id) == claim:
                        self.claims.pop(device.device_id, None)
            return True
        deadline = _deadline(payload.get("permit_deadline"))
        server_now = _deadline(payload.get("server_now"))
        if deadline is not None and server_now is not None:
            remaining = (deadline - server_now).total_seconds() - (time.monotonic() - started)
            deadline = self.clock() + timedelta(seconds=max(0, remaining))
        try:
            signed = base64.b64decode(payload["command_frame_b64"], validate=True)
            command, _ = parse_unverified_frame(signed)
        except (KeyError, ValueError, FrameError):
            return True
        with self.lock:
            if self.claims.get(device.device_id) != claim:
                return True
            self.claims.pop(device.device_id, None)
        if (deadline is None or deadline <= self.clock()
                or command.command_id != claim.command_id
                or command.radio_address != device.radio_address
                or command.opcode is not (Opcode.STOP if claim.kind == "STOP" else Opcode.ALERT)
                or type(payload.get("attempt_id")) is not int
                or payload.get("claim_generation") != claim.generation):
            _logger.warning("EM1 signed permit rejected locally device=%s command=%d",
                            device.device_id, claim.command_id)
            return True
        attempt = Attempt(device.device_id, claim.command_id, payload["attempt_id"],
                          claim.generation, hashlib.sha256(signed).hexdigest())
        queued = self._enqueue_frame(signed, priority=0 if claim.kind == "STOP" else 2,
                                     deadline=deadline, attempt=attempt)
        _logger.info("EM1 permit device=%s command=%d attempt=%d queued=%s",
                     device.device_id, claim.command_id, attempt.attempt_id, queued)
        return True

    def _forward_tx(self, envelope):
        with self.lock:
            attempt = self.reports.get(envelope.command_id)
        if attempt is None:
            _logger.info("EM1 TX result cannot be attributed command=%d", envelope.command_id)
            return True
        device = self.devices.get(attempt.device_id)
        if device is None:
            return True
        raw = (f"TX_DONE|{envelope.command_id:016x}" if envelope.kind == "TX_DONE"
               else f"TX_ERROR|{envelope.command_id:016x}|{envelope.error_code}")
        status, _ = self.api.call(device, "POST",
            f"emergency-commands/{attempt.command_id}/transmissions", body={
                "attempt_id": attempt.attempt_id,
                "claim_generation": attempt.generation,
                "frame_sha256": attempt.frame_sha256,
                "envelope": raw,
            })
        return status is not None
