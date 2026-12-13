"""Dynamic development simulator on the existing backend and PostgreSQL DB."""

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

from api.gateway import bridge
from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from database import create_app
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from services.device.provisioning_verification import proof_for_testing
from simulation.development import _base_url, _database_identity
from simulation.dynamic import load_agent
from simulation.emergency import SimulatedGateway, SimulatedNode


def _state_directory(identity):
    root = Path(os.getenv("EM1_DEV_STATE_PATH", ".simulator/em1-dynamic-state")).resolve()
    marker = root / "pairing.json"
    expected = {"version": 1, "database_identity": identity}
    if root.exists():
        if marker.is_symlink() or not marker.is_file() \
                or json.loads(marker.read_text(encoding="utf-8")) != expected:
            raise ValueError("Dynamic simulator state belongs to another database")
    else:
        root.mkdir(parents=True)
        DirectoryEnrollmentSecrets(root)._protect_directory()
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
    return root


class DynamicDevelopmentRuntime:
    """Refresh a five-node simulated fleet without replacing persistent nodes."""

    def __init__(self, status_class, interval_seconds, *, session=None, output=print):
        self.app = create_app()
        if self.app.testing:
            raise ValueError("Development simulator requires Flask TESTING disabled")
        self.identity = _database_identity()
        self.base_url = _base_url()
        self.agent = load_agent(self.identity)
        path = self.app.config.get("DEVICE_PROVISIONING_SECRET_DIR")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Device provisioning secret directory is required")
        self.store = DirectoryEnrollmentSecrets(path)
        self.root = _state_directory(self.identity)
        self.session = session or requests.Session()
        self.output = output
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.discovery_thread = None
        self.discovery_error = None
        self.nodes = {}
        self.configs = {}
        self.proof_attempts = {}
        self.upstream = status_class({}, self._status_line, interval_seconds)
        self.transport = SimulatedGateway([])
        self.runtime = None
        self.old_bridge_devices = bridge.DEVICES
        self.old_urls = (bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL,
                         bridge.HEARTBEAT_API_URL)

    def _agent_headers(self):
        return {"X-Simulator-Agent": self.agent["agent_secret"]}

    def _request(self, method, path, *, agent=False, body=None):
        response = self.session.request(method, self.base_url + path,
            headers=self._agent_headers() if agent else {}, json=body, timeout=5)
        if response.status_code != 200:
            raise RuntimeError(f"Dynamic simulator API rejected {path}: HTTP {response.status_code}")
        result = response.json()
        if not isinstance(result, dict):
            raise TypeError("Invalid dynamic simulator response")
        return result

    def _check_backend(self):
        health = self._request("GET", "/api/em1/development-health")
        digest = hashlib.sha256(bytes.fromhex(self.agent["agent_secret"])).hexdigest()
        if (health.get("mode") != "development_simulation_dynamic"
                or health.get("database_identity") != self.identity
                or health.get("agent_sha256") != digest):
            raise ValueError("Development backend and simulator agent are not paired")

    def _status_line(self, line):
        fields = line.split("|")
        if len(fields) != 6:
            return
        with self.lock:
            node = self.nodes.get(fields[2])
            if node is None or not node.online:
                return
            fields[-1] = "1" if node.alarm else "0"
            self.transport.emit("|".join(fields).encode("ascii"))

    def _node_path(self, device_id):
        # Device IDs are database identities, not filesystem path components.
        digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:32]
        return self.root / f"node-{digest}.json"

    def _build_node(self, row, versions):
        room = row["room_number"]
        device_id = row["device_id"]
        address = row["radio_address"]
        if (not isinstance(room, str) or not room or not room.isascii() or "|" in room
                or not isinstance(device_id, str) or not device_id
                or type(address) is not int or not 1 <= address <= 65534
                or not versions):
            raise ValueError("Invalid dynamic simulator device routing")
        existing = self.nodes.get(room)
        if existing is not None and (existing.device_id != device_id or existing.address != address):
            raise ValueError("Existing simulated node identity or address changed")
        first = versions[0]
        node = existing or SimulatedNode(device_id, address, first["radio_key_id"],
            first["material"].radio_key, self._node_path(device_id))
        for item in versions:
            node.install_key(item["radio_key_id"], item["material"].radio_key,
                active=item["enrollment_id"] == row.get("active_enrollment_id"))
        return node

    def refresh_once(self):
        payload = self._request("GET", "/api/em1/development/devices", agent=True)
        rows = payload.get("devices")
        if payload.get("version") != 1 or not isinstance(rows, list) or len(rows) > 5:
            raise ValueError("Invalid or over-capacity dynamic simulator discovery")
        room_ids = set()
        device_ids = set()
        addresses = set()
        prepared = {}
        bridge_devices = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("versions"), list):
                raise TypeError("Invalid dynamic simulator device")
            room, device_id, address = (row.get("room_number"), row.get("device_id"),
                                        row.get("radio_address"))
            if room in room_ids or device_id in device_ids or address in addresses:
                raise ValueError("Duplicate dynamic simulator identity or routing")
            room_ids.add(room)
            device_ids.add(device_id)
            addresses.add(address)
            versions = []
            for item in row["versions"]:
                if not isinstance(item, dict) or type(item.get("enrollment_id")) is not int \
                        or type(item.get("radio_key_id")) is not int:
                    raise ValueError("Invalid dynamic simulator enrollment metadata")
                material = self.store.get(item.get("secret_ref"))
                if material is None:
                    raise ValueError("Dynamic simulator enrollment bundle is unavailable")
                versions.append({**item, "material": material})
            node = self._build_node(row, versions)
            active = next((item for item in versions
                           if item["enrollment_id"] == row.get("active_enrollment_id")), None)
            if row.get("active_enrollment_id") is not None and active is None:
                raise ValueError("Active simulator enrollment is missing")
            if active is not None:
                bridge_devices.append(BridgeDevice(device_id, active["material"].http_key,
                                                   address))
            prepared[room] = (row, node, versions)
        with self.lock:
            old_rooms = set(self.nodes)
            for room in old_rooms - set(prepared):
                self.upstream.remove_node(room)
            self.nodes = {room: node for room, (_, node, _) in prepared.items()}
            self.configs = prepared
            self.transport.refresh_nodes(list(self.nodes.values()))
            if self.runtime is not None:
                self.runtime.refresh_devices(bridge_devices)
            bridge.DEVICES = {
                room: {"room_id": row["room_id"], "device_id": row["device_id"],
                       "device_key": next(item["material"].http_key for item in versions
                                          if item["enrollment_id"] == row["active_enrollment_id"])}
                for room, (row, _, versions) in prepared.items()
                if row.get("active_enrollment_id") is not None}
            for room in set(prepared) - old_rooms:
                self.upstream.add_node(room)
        self._prove_pending(prepared)
        self.discovery_error = None
        return len(prepared)

    def _prove_pending(self, prepared):
        for row, node, versions in prepared.values():
            if not node.online:
                continue
            for item in versions:
                if item.get("stage") != "CONFIGURATION_ISSUED":
                    continue
                for purpose, field in (("HTTP", "http_verified"), ("RADIO", "radio_verified")):
                    if item.get(field):
                        continue
                    key = (item["enrollment_id"], purpose)
                    if time.monotonic() - self.proof_attempts.get(key, -100) < 5:
                        continue
                    self.proof_attempts[key] = time.monotonic()
                    challenge = self._request("POST",
                        f"/api/em1/development/enrollments/{item['enrollment_id']}/challenges",
                        agent=True, body={"purpose": purpose})
                    proof = proof_for_testing(item["material"], device_id=row["device_id"],
                        enrollment_id=item["enrollment_id"], purpose=purpose,
                        nonce_hex=challenge["nonce_hex"])
                    path = (f"/devices/{quote(row['device_id'], safe='')}/enrollments/"
                            f"{item['enrollment_id']}/proofs")
                    result = self._request("POST", path, body={
                        "challenge_id": challenge["challenge_id"],
                        "nonce_hex": challenge["nonce_hex"], "proof_hex": proof})
                    if result.get("verified") is not True:
                        raise RuntimeError("Simulated node possession proof was rejected")

    def _discovery_loop(self):
        while not self.stop_event.wait(2):
            try:
                self.refresh_once()
            except (requests.RequestException, OSError, TypeError, ValueError, RuntimeError) as error:
                message = type(error).__name__
                if message != self.discovery_error:
                    self.output(f"Dynamic simulator refresh failed: {message}")
                self.discovery_error = message

    def start(self):
        self._check_backend()
        bridge.ASSISTANCE_API_URL = self.base_url + "/assistance-requests"
        bridge.OCCUPANCY_API_URL = self.base_url + "/api/occupancy/events"
        bridge.HEARTBEAT_API_URL = self.base_url + "/api/gateway/devices"
        self.runtime = EmergencyBridge(transport=self.transport, devices=[],
            api=GatewayHttpClient(self.base_url), status_handler=bridge.process_message,
            em1_enabled=True).start()
        self.refresh_once()
        self.discovery_thread = threading.Thread(target=self._discovery_loop,
            name="dynamic-simulator-discovery", daemon=True)
        self.discovery_thread.start()
        return self

    def stop(self):
        self.stop_event.set()
        if self.discovery_thread is not None:
            self.discovery_thread.join(timeout=5)
        self.upstream.stop_all()
        if self.runtime is not None:
            self.runtime.stop()
        bridge.DEVICES = self.old_bridge_devices
        (bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL,
         bridge.HEARTBEAT_API_URL) = self.old_urls

    def restart_bridge(self):
        with self.lock:
            if self.runtime is not None:
                self.runtime.stop()
            self.transport = SimulatedGateway(list(self.nodes.values()))
            devices = [BridgeDevice(row["device_id"], item["material"].http_key,
                                    row["radio_address"])
                       for row, _, versions in self.configs.values()
                       for item in versions
                       if item["enrollment_id"] == row.get("active_enrollment_id")]
            self.runtime = EmergencyBridge(transport=self.transport, devices=devices,
                api=GatewayHttpClient(self.base_url), status_handler=bridge.process_message,
                em1_enabled=True).start()

    def restart_node(self, room):
        with self.lock:
            row, _, versions = self.configs[room]
            first = versions[0]
            node = SimulatedNode(row["device_id"], row["radio_address"],
                first["radio_key_id"], first["material"].radio_key,
                self._node_path(row["device_id"]))
            for item in versions:
                node.install_key(item["radio_key_id"], item["material"].radio_key,
                    active=item["enrollment_id"] == row.get("active_enrollment_id"))
            self.nodes[room] = node
            self.configs[room] = (row, node, versions)
            self.transport.refresh_nodes(list(self.nodes.values()))


def run(status_class, interval_seconds):
    runtime = DynamicDevelopmentRuntime(status_class, interval_seconds)
    try:
        runtime.start()
        print("Dynamic development simulator connected to", runtime.base_url)
        print("status | occupied/available/help/clear ROOM | online/offline ROOM | button ROOM | restart ROOM")
        print("drop ALERT/STOP/ACK/REPORT_RECEIPT | reject-stop ROOM | delay SECONDS | duplicate on/off")
        print("ack-first on/off | bridge-restart | refresh | quit")
        while True:
            try:
                parts = input("sim> ").strip().split()
            except (EOFError, KeyboardInterrupt):
                break
            if not parts:
                continue
            action = parts[0]
            if action == "quit":
                break
            try:
                if action == "status":
                    with runtime.lock:
                        for room, node in runtime.nodes.items():
                            print(room, node.device_id, "online", node.online,
                                  "alarm", node.alarm, "active", node.state["active"])
                    if runtime.discovery_error:
                        print("Discovery error:", runtime.discovery_error)
                elif action == "refresh":
                    print("Discovered", runtime.refresh_once(), "simulated devices")
                elif action == "bridge-restart":
                    runtime.restart_bridge()
                elif action == "drop":
                    if parts[1] not in ("ALERT", "STOP", "ACK", "REPORT_RECEIPT"):
                        raise ValueError("Unsupported frame kind")
                    runtime.transport.drop.add(parts[1])
                elif action == "delay":
                    seconds = float(parts[1])
                    if not 0 <= seconds <= 60:
                        raise ValueError("Delay must be 0–60 seconds")
                    runtime.transport.delay = seconds
                elif action in ("duplicate", "ack-first"):
                    if parts[1] not in ("on", "off"):
                        raise ValueError("Choose on or off")
                    setattr(runtime.transport, "duplicate" if action == "duplicate" else "ack_before_tx",
                            parts[1] == "on")
                else:
                    room = parts[1]
                    with runtime.lock:
                        node = runtime.nodes[room]
                        if action in ("occupied", "available", "help", "clear"):
                            field = "occupancy" if action in ("occupied", "available") else "assistance"
                            value = {"occupied": "OCCUPIED", "available": "AVAILABLE",
                                     "help": "REQUESTED", "clear": "NONE"}[action]
                            if field == "assistance":
                                node.assistance = value
                            runtime.upstream.update_node(room, field, value)
                        elif action in ("online", "offline"):
                            node.online = action == "online"
                            (runtime.upstream.resume_node if node.online else runtime.upstream.pause_node)(room)
                        elif action == "button":
                            runtime.upstream.update_node(room, "assistance", node.press_button())
                        elif action == "reject-stop":
                            node.reject_next_stop()
                        elif action == "restart":
                            runtime.restart_node(room)
                        else:
                            raise ValueError("Unknown command")
            except (IndexError, KeyError, TypeError, ValueError, RuntimeError,
                    requests.RequestException) as error:
                print("Simulator command rejected:", type(error).__name__)
    finally:
        runtime.stop()
        print("Simulator stopped")
