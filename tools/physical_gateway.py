"""Run one Gateway Bridge for provisioned physical Room Nodes.

Run on the backend computer over loopback, or over an authenticated SSH
loopback tunnel when the Gateway is on another computer. A Gateway manifest
holds an HTTP key only.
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
import re
import sys
import threading
import time
from pathlib import Path

import requests

from api.gateway import bridge as status_bridge
from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from api.gateway.transport import SerialDuplexTransport

BASE_URL = "http://127.0.0.1:5000"
_last_presence_warning = 0.0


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


def _load_manifests(*, manifest=None, manifest_dir=None, allow_empty=False):
    """Load an explicit manifest or all provisioned Gateway manifests in a folder."""
    if (manifest is None) == (manifest_dir is None):
        raise ValueError("Select one manifest source")
    if manifest is not None:
        paths = [Path(manifest)]
    else:
        directory = Path(manifest_dir)
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise ValueError("Private Gateway manifest directory is unavailable")
        paths = sorted(directory.glob("physical-gateway-*.json")) if directory.exists() else []
    if not paths and not (allow_empty and manifest_dir is not None):
        raise ValueError("Gateway requires at least one private device manifest")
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
        self.lock = threading.Lock()
        self.started = False

    def start(self):
        self.started = True
        for room, work_queue in self.queues.items():
            self._start_worker(room, work_queue)
        return self

    def _start_worker(self, room, work_queue):
        thread = threading.Thread(target=self._worker, args=(room, work_queue),
                                  name=f"physical-status-{room}", daemon=True)
        self.threads.append(thread)
        thread.start()

    def add_room(self, room):
        with self.lock:
            if room in self.queues:
                return
            work_queue = queue.Queue(maxsize=16)
            self.queues[room] = work_queue
            if not self.stop_event.is_set() and self.started:
                self._start_worker(room, work_queue)

    def handle(self, message):
        parts = message.split("|", 3)
        with self.lock:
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
    session._gateway_refresh_token = login["refresh_token"]
    session._gateway_refresh_at = time.monotonic() + min(
        600, max(30, int(login.get("access_token_expires_in", 900)) - 60))
    return session


def _refresh_administrator_session(session):
    if not hasattr(session, "_gateway_refresh_token") \
            or time.monotonic() < session._gateway_refresh_at:
        return
    response = session.post(BASE_URL + "/api/auth/refresh", headers={
        "Authorization": "Bearer " + session._gateway_refresh_token}, timeout=8)
    if response.status_code != 200:
        raise RuntimeError("Gateway administrator session expired; restart and sign in")
    tokens = response.json()
    session.headers["Authorization"] = "Bearer " + tokens["access_token"]
    session._gateway_refresh_token = tokens["refresh_token"]
    session._gateway_refresh_at = time.monotonic() + min(
        600, max(30, int(tokens.get("access_token_expires_in", 900)) - 60))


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


def _provisioning_status(session, manifest):
    response = session.get(BASE_URL + f"/devices/{manifest['device_id']}/provisioning",
                           timeout=5)
    if response.status_code != 200:
        raise RuntimeError("Physical node provisioning status is unavailable")
    return response.json()


def _report_presence(session, runtime):
    """Diagnostic only: never substitutes for a Room Node heartbeat or EM1 ACK."""
    global _last_presence_warning
    if not hasattr(session, "post") or not hasattr(runtime, "devices"):
        return False
    with runtime.lock:
        device_ids = sorted(runtime.devices)
    try:
        response = session.post(BASE_URL + "/devices/physical-gateway/presence",
                                json={"device_ids": device_ids}, timeout=3)
        if response.status_code == 200:
            return True
        reason = f"HTTP {response.status_code}"
    except requests.RequestException as error:
        reason = type(error).__name__
    if time.monotonic() - _last_presence_warning >= 30:
        _last_presence_warning = time.monotonic()
        logging.getLogger(__name__).warning(
            "Gateway routing report deferred reason=%s", reason)
    return False


def _discover(manifests, session, health, runtime, dispatcher, deferred_changes=None):
    """Add only newly active nodes; never disrupt current emergency workers."""
    added = []
    deferred_changes = deferred_changes if deferred_changes is not None else set()
    for manifest in manifests:
        if manifest["device_id"] in runtime.devices:
            existing = runtime.devices[manifest["device_id"]]
            room = next((number for number, value in status_bridge.DEVICES.items()
                         if value["device_id"] == manifest["device_id"]), None)
            if ((existing.radio_address != manifest["radio_address"]
                    or not hmac.compare_digest(existing.device_key, manifest["http_key"])
                    or room != manifest["room_number"])
                    and manifest["device_id"] not in deferred_changes):
                logging.getLogger(__name__).warning(
                    "Gateway configuration change deferred for active device=%s",
                    manifest["device_id"])
                deferred_changes.add(manifest["device_id"])
            continue
        try:
            if (manifest["database_identity"] != health["database_identity"]
                    or manifest["agent_sha256"] != health["agent_sha256"]):
                raise RuntimeError("Gateway manifest is paired to a different backend")
            status = _provisioning_status(session, manifest)
            if (status.get("device_kind") != "PHYSICAL"
                    or status.get("enrollment", {}).get("enrollment_id") !=
                    manifest["enrollment_id"]):
                raise RuntimeError("Gateway manifest does not match the current enrollment")
            if status.get("enrollment_stage") == "CONFIGURATION_ISSUED" \
                    and status.get("verification", {}).get("radio") is True \
                    and status.get("verification", {}).get("http") is not True:
                _verify_http(session, manifest)
                status = _provisioning_status(session, manifest)
                logging.getLogger(__name__).info(
                    "Gateway credential verified device=%s", manifest["device_id"])
            if status.get("enrollment_stage") != "ACTIVE":
                continue
            _check_active(session, manifest)
            device = BridgeDevice(manifest["device_id"], manifest["http_key"],
                                  manifest["radio_address"])
            with runtime.lock:
                current = list(runtime.devices.values())
            dispatcher.add_room(manifest["room_number"])
            runtime.refresh_devices(current + [device])
            status_bridge.DEVICES[manifest["room_number"]] = {
                "room_id": manifest["room_id"], "device_id": manifest["device_id"],
                "device_key": manifest["http_key"]}
            added.append(manifest["device_id"])
        except (OSError, ValueError, RuntimeError, requests.RequestException) as error:
            logging.getLogger(__name__).warning(
                "Gateway discovery deferred device=%s reason=%s",
                manifest["device_id"], type(error).__name__)
    return added


def _open_gateway(port, *, controlled):
    transport = SerialDuplexTransport(port=port, baudrate=9600, timeout=1)
    expected = b"HELLO|EM1|TX_READY" if controlled else b"HELLO|EM1|TX_DISABLED"
    deadline = time.monotonic() + 10
    observed_mode = None
    other_lines = 0
    while time.monotonic() < deadline:
        line = transport.readline().strip()
        if line == expected:
            return transport
        if line in (b"HELLO|EM1|TX_READY", b"HELLO|EM1|TX_DISABLED"):
            observed_mode = line.rsplit(b"|", 1)[-1].decode("ascii")
        elif line:
            other_lines = min(other_lines + 1, 99)
    transport.close()
    expected_mode = "TX_READY" if controlled else "TX_DISABLED"
    observed = observed_mode or ("other serial lines" if other_lines else "no banner")
    raise RuntimeError(
        f"Gateway firmware readiness mismatch: expected {expected_mode}, "
        f"observed {observed} within 10 seconds (other_lines={other_lines})"
    )


def _safe_startup_reason(error):
    """Expose only messages produced from fixed, nonsecret readiness states."""
    if isinstance(error, RuntimeError):
        message = str(error)
        if (message == "Gateway administrator session expired; restart and sign in"
                or re.fullmatch(
                    r"Gateway firmware readiness mismatch: expected TX_(?:READY|DISABLED), "
                    r"observed (?:TX_READY|TX_DISABLED|other serial lines|no banner) "
                    r"within 10 seconds \(other_lines=(?:[0-9]|[1-9][0-9])\)",
                    message)):
            return message
    return type(error).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--manifest", type=Path)
    source.add_argument("--manifest-dir", type=Path,
                        help="Private folder containing physical-gateway-*.json files")
    parser.add_argument("--port", help="Gateway USB serial port, e.g. COM19 or /dev/ttyUSB0")
    parser.add_argument("--verify-http", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--controlled-em1-test", action="store_true")
    parser.add_argument("--log-file", type=Path,
                        help="Append non-secret Gateway diagnostics to this file")
    parser.add_argument("--stop-file", type=Path,
                        help="Exit cleanly when this launcher-owned file appears")
    args = parser.parse_args()
    if args.manifest is None and args.manifest_dir is None:
        args.manifest_dir = Path(os.getenv("PHYSICAL_GATEWAY_MANIFEST_DIR",
            str(Path(__file__).resolve().parent.parent / ".simulator")))
    if not args.verify_http and not args.run:
        parser.error("Select --verify-http or --run")
    if args.run and not args.port:
        parser.error("--run requires --port")
    manifests = _load_manifests(manifest=args.manifest, manifest_dir=args.manifest_dir,
                                allow_empty=args.run)
    if manifests:
        health = _backend_health(manifests[0])
    else:
        response = requests.get(BASE_URL + "/api/em1/development-health", timeout=5)
        if response.status_code != 200 or response.json().get("mode") != "development_simulation_dynamic":
            raise RuntimeError("Local development EM1 backend is unavailable")
        health = response.json()
    if args.controlled_em1_test and (
            not args.run or os.getenv("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") != "1"
            or health.get("physical_test_transmit_enabled") is not True):
        raise SystemExit("Controlled EM1 test requires explicit backend and Gateway host gates")
    session = _administrator_session()
    if args.verify_http:
        for manifest in manifests:
            status = _provisioning_status(session, manifest)
            if status.get("enrollment_stage") == "CONFIGURATION_ISSUED" \
                    and status.get("verification", {}).get("http") is not True:
                _verify_http(session, manifest)
            print(f"Gateway HTTP possession checked: {manifest['device_id']}")
        print("Activate verified devices in Device Management.")
        if not args.run:
            return
    if args.run:
        handlers = [logging.StreamHandler(sys.stderr)]
        if args.log_file is not None:
            args.log_file.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
        logging.basicConfig(level=logging.INFO, handlers=handlers, force=True,
                            format="%(levelname)s %(name)s: %(message)s")
        logging.getLogger(__name__).info(
            "Gateway manifest source=%s configured_nodes=%d",
            args.manifest if args.manifest is not None else args.manifest_dir,
            len(manifests))
        status_bridge.BASE_URL = BASE_URL
        status_bridge.ASSISTANCE_API_URL = BASE_URL + "/assistance-requests"
        status_bridge.OCCUPANCY_API_URL = BASE_URL + "/api/occupancy/events"
        status_bridge.HEARTBEAT_API_URL = BASE_URL + "/api/gateway/devices"
        startup_error = None
        while True:
            if args.stop_file is not None and args.stop_file.exists():
                logging.getLogger(__name__).info("Gateway Bridge stopping by launcher request")
                return
            try:
                _refresh_administrator_session(session)
                latest = _load_manifests(manifest=args.manifest,
                    manifest_dir=args.manifest_dir, allow_empty=True)
                active = []
                for manifest in latest:
                    try:
                        _check_active(session, manifest)
                        active.append(manifest)
                    except RuntimeError as error:
                        # Staged nodes are verified by the discovery loop.
                        logging.getLogger(__name__).info(
                            "Gateway startup routing deferred device=%s reason=%s",
                            manifest["device_id"], type(error).__name__)
                transport = _open_gateway(args.port, controlled=args.controlled_em1_test)
            except (OSError, ValueError, RuntimeError, KeyError,
                    requests.RequestException) as error:
                reason = _safe_startup_reason(error)
                if reason != startup_error:
                    logging.getLogger(__name__).warning(
                        "Waiting for Gateway USB and backend readiness port=%s reason=%s",
                        args.port, reason)
                    startup_error = reason
                time.sleep(3)
                continue
            startup_error = None
            status_bridge.DEVICES = {manifest["room_number"]: {
                "room_id": manifest["room_id"], "device_id": manifest["device_id"],
                "device_key": manifest["http_key"]} for manifest in active}
            devices = [BridgeDevice(manifest["device_id"], manifest["http_key"],
                                    manifest["radio_address"]) for manifest in active]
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
                logging.getLogger(__name__).info(
                    "Gateway Bridge connected port=%s active_nodes=%d", args.port, len(active))
                for manifest in active:
                    logging.getLogger(__name__).info(
                        "Gateway routing active device=%s room=%s",
                        manifest["device_id"], manifest["room_number"])
                _report_presence(session, runtime)
                last_presence_report = time.monotonic()
                deferred_changes = set()
                while not runtime.stop_event.wait(3):
                    if args.stop_file is not None and args.stop_file.exists():
                        logging.getLogger(__name__).info("Gateway Bridge stopping by launcher request")
                        return
                    try:
                        _refresh_administrator_session(session)
                        latest = _load_manifests(manifest=args.manifest,
                            manifest_dir=args.manifest_dir, allow_empty=True)
                        for device_id in _discover(latest, session, health, runtime,
                                                   dispatcher, deferred_changes):
                            logging.getLogger(__name__).info(
                                "Gateway discovered active Room Node device=%s", device_id)
                    except (OSError, ValueError, RuntimeError, KeyError,
                            requests.RequestException) as error:
                        logging.getLogger(__name__).warning(
                            "Gateway configuration refresh deferred: %s", type(error).__name__)
                    if time.monotonic() - last_presence_report >= 6:
                        _report_presence(session, runtime)
                        last_presence_report = time.monotonic()
            finally:
                if runtime is not None:
                    runtime.stop()
                else:
                    transport.close()
                dispatcher.stop()
            if not isinstance(transport, SerialDuplexTransport):
                return  # In-memory transport used by the isolated launcher harness.
            logging.getLogger(__name__).warning(
                "Gateway USB connection lost; waiting to reconnect port=%s", args.port)
            time.sleep(3)


if __name__ == "__main__":
    main()
