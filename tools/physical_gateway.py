"""Run one Gateway Bridge for up to five provisioned physical Room Nodes.

Run on the Gateway laptop over an authenticated SSH loopback tunnel to the
original backend laptop. The transferred manifest holds an HTTP key only.
Physical EM1 downlink needs independent backend, host, and firmware gates.
"""

import argparse
import getpass
import hashlib
import hmac
import json
import logging
import os
import queue
import threading
import time
from pathlib import Path

import requests

from api.gateway import bridge as status_bridge
from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from api.gateway.transport import SerialDuplexTransport

BASE_URL = "http://127.0.0.1:5000"


def _load_manifest(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Private Gateway manifest is unavailable")
    data = json.loads(path.read_text(encoding="utf-8"))
    required = {"version", "device_id", "room_id", "room_number", "radio_address",
                "enrollment_id", "http_key", "database_identity", "agent_sha256"}
    if (set(data) != required or data["version"] != 1
            or not isinstance(data["device_id"], str)
            or not isinstance(data["room_number"], str)
            or not isinstance(data["room_id"], int)
            or not isinstance(data["radio_address"], int)
            or not 1 <= data["radio_address"] <= 65534
            or not isinstance(data["enrollment_id"], int)
            or not isinstance(data["http_key"], str)
            or len(data["http_key"]) < 40
            or not isinstance(data["database_identity"], dict)
            or not isinstance(data["agent_sha256"], str)):
        raise ValueError("Invalid private Gateway manifest")
    return data


def _load_manifests(*, manifest=None, manifest_dir=None):
    """Load an explicit manifest or all provisioned Gateway manifests in a folder."""
    if (manifest is None) == (manifest_dir is None):
        raise ValueError("Select one manifest source")
    if manifest is not None:
        paths = [Path(manifest)]
    else:
        directory = Path(manifest_dir)
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Private Gateway manifest directory is unavailable")
        paths = sorted(directory.glob("physical-gateway-*.json"))
    if not 1 <= len(paths) <= 5:
        raise ValueError("Gateway requires one to five private device manifests")
    manifests = [_load_manifest(path) for path in paths]
    for field in ("device_id", "room_id", "room_number", "radio_address",
                  "enrollment_id", "http_key"):
        values = [item[field] for item in manifests]
        if len(set(values)) != len(values):
            raise ValueError(f"Conflicting Gateway manifests: {field}")
    for item in manifests[1:]:
        if (item["database_identity"] != manifests[0]["database_identity"]
                or item["agent_sha256"] != manifests[0]["agent_sha256"]):
            raise ValueError("Gateway manifests are paired to different backends")
    return manifests


class PhysicalStatusDispatcher:
    """Keep slow telemetry HTTP calls from one room out of other room queues."""

    def __init__(self, room_numbers, handler):
        self.handler = handler
        self.stop_event = threading.Event()
        self.queues = {room: queue.Queue(maxsize=16) for room in room_numbers}
        self.threads = []

    def start(self):
        for room, work_queue in self.queues.items():
            thread = threading.Thread(target=self._worker, args=(room, work_queue),
                                      name=f"physical-status-{room}", daemon=True)
            self.threads.append(thread)
            thread.start()
        return self

    def handle(self, message):
        parts = message.split("|", 3)
        work_queue = self.queues.get(parts[2]) if len(parts) == 4 else None
        if work_queue is None:
            # The existing parser owns validation and bounded diagnostics.
            self.handler(message)
            return
        try:
            work_queue.put_nowait(message)
        except queue.Full:
            logging.getLogger(__name__).warning("STATUS queue full for room=%s", parts[2])

    def _worker(self, room, work_queue):
        while not self.stop_event.is_set():
            try:
                message = work_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.handler(message)
            except Exception as error:  # noqa: BLE001 -- isolate per-room HTTP failures
                logging.getLogger(__name__).warning(
                    "STATUS forwarding failed room=%s error=%s", room, type(error).__name__)

    def stop(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=16)


def _post(session, path, body):
    response = session.post(BASE_URL + path, json=body, timeout=8)
    if response.status_code >= 400:
        raise RuntimeError(f"Backend rejected Gateway verification: HTTP {response.status_code}")
    return response.json()


def _administrator_session():
    username = input("Existing administrator username: ").strip()
    password = getpass.getpass("Administrator password: ")
    session = requests.Session()
    login = _post(session, "/api/auth/login", {"username": username, "password": password})
    if login.get("user", {}).get("role_name") != "ADMIN":
        raise RuntimeError("An active administrator account is required")
    session.headers["Authorization"] = "Bearer " + login["access_token"]
    return session


def _backend_health(manifest):
    response = requests.get(BASE_URL + "/api/em1/development-health", timeout=5)
    if response.status_code != 200:
        raise RuntimeError("The loopback SSH tunnel does not reach development EM1")
    health = response.json()
    if (health.get("mode") != "development_simulation_dynamic"
            or health.get("database_identity") != manifest["database_identity"]
            or health.get("agent_sha256") != manifest["agent_sha256"]):
        raise RuntimeError("Gateway manifest is paired to a different backend")
    return health


def _verify_http(session, manifest):
    base = (f"/devices/{manifest['device_id']}/enrollments/"
            f"{manifest['enrollment_id']}")
    challenge = _post(session, base + "/challenges", {"purpose": "HTTP"})
    body = (b"DEV-PROV-HTTP-v1\0" + manifest["device_id"].encode("utf-8")
            + b"\0" + manifest["enrollment_id"].to_bytes(8, "big")
            + bytes.fromhex(challenge["nonce_hex"]))
    proof = hmac.new(manifest["http_key"].encode("ascii"), body, hashlib.sha256).hexdigest()
    result = _post(session, base + "/proofs", {"challenge_id": challenge["challenge_id"],
        "nonce_hex": challenge["nonce_hex"], "proof_hex": proof})
    if result.get("verified") is not True:
        raise RuntimeError("Backend rejected the Gateway HTTP credential proof")


def _check_active(session, manifest):
    response = session.get(BASE_URL + f"/devices/{manifest['device_id']}/provisioning",
                           timeout=5)
    if response.status_code != 200:
        raise RuntimeError("Provisioning status is unavailable")
    status = response.json()
    if (status.get("device_kind") != "PHYSICAL"
            or status.get("enrollment_stage") != "ACTIVE"
            or status.get("enrollment", {}).get("enrollment_id") != manifest["enrollment_id"]
            or status.get("radio_address") != manifest["radio_address"]
            or status.get("room", {}).get("room_id") != manifest["room_id"]
            or status.get("room", {}).get("room_number") != manifest["room_number"]):
        raise RuntimeError("Physical node is not active with the manifest identity")


def _open_gateway(port, *, controlled):
    transport = SerialDuplexTransport(port=port, baudrate=9600, timeout=1)
    expected = b"HELLO|EM1|TX_READY" if controlled else b"HELLO|EM1|TX_DISABLED"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if transport.readline().strip() == expected:
            return transport
    transport.close()
    raise RuntimeError("Gateway firmware readiness does not match the selected test mode")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest", type=Path)
    source.add_argument("--manifest-dir", type=Path,
                        help="Private folder containing physical-gateway-*.json files")
    parser.add_argument("--port", help="Gateway USB serial port, e.g. /dev/ttyUSB0")
    parser.add_argument("--verify-http", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--controlled-em1-test", action="store_true")
    args = parser.parse_args()
    if not args.verify_http and not args.run:
        parser.error("Select --verify-http or --run")
    if args.run and not args.port:
        parser.error("--run requires --port")
    manifests = _load_manifests(manifest=args.manifest, manifest_dir=args.manifest_dir)
    health = _backend_health(manifests[0])
    if args.controlled_em1_test and (
            not args.run or os.getenv("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") != "1"
            or health.get("physical_test_transmit_enabled") is not True):
        raise SystemExit("Controlled EM1 test requires explicit backend and Gateway host gates")
    session = _administrator_session()
    if args.verify_http:
        for manifest in manifests:
            _verify_http(session, manifest)
            print(f"Gateway HTTP possession verified: {manifest['device_id']}")
        print("Activate verified devices in Device Management.")
        if not args.run:
            return
    if args.run:
        logging.basicConfig(level=logging.INFO,
                            format="%(levelname)s %(name)s: %(message)s")
        for manifest in manifests:
            _check_active(session, manifest)
        status_bridge.BASE_URL = BASE_URL
        status_bridge.ASSISTANCE_API_URL = BASE_URL + "/assistance-requests"
        status_bridge.OCCUPANCY_API_URL = BASE_URL + "/api/occupancy/events"
        status_bridge.HEARTBEAT_API_URL = BASE_URL + "/api/gateway/devices"
        status_bridge.DEVICES = {manifest["room_number"]: {
            "room_id": manifest["room_id"], "device_id": manifest["device_id"],
            "device_key": manifest["http_key"]} for manifest in manifests}
        devices = [BridgeDevice(manifest["device_id"], manifest["http_key"],
                                manifest["radio_address"]) for manifest in manifests]
        transport = _open_gateway(args.port, controlled=args.controlled_em1_test)
        dispatcher = PhysicalStatusDispatcher(status_bridge.DEVICES,
                                              status_bridge.process_message)
        runtime = None
        try:
            runtime = EmergencyBridge(transport=transport, devices=devices,
                api=GatewayHttpClient(BASE_URL), status_handler=dispatcher.handle,
                em1_enabled=args.controlled_em1_test,
                physical_test_enabled=args.controlled_em1_test)
            dispatcher.start()
            runtime.start()
            print("Gateway Bridge running; Ctrl+C to stop.")
            while not runtime.stop_event.wait(1):
                pass
        finally:
            if runtime is not None:
                runtime.stop()
            else:
                transport.close()
            dispatcher.stop()


if __name__ == "__main__":
    main()
