"""Run the existing Gateway Bridge with one explicitly provisioned physical node.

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
import time
from pathlib import Path

import requests

from api.gateway import bridge as status_bridge
from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from api.gateway.transport import SerialDuplexTransport

BASE_URL = "http://127.0.0.1:5000"


def _load_manifest(path):
    path = Path(path).resolve()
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
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--port", help="Gateway USB serial port, e.g. COM5")
    parser.add_argument("--verify-http", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--controlled-em1-test", action="store_true")
    args = parser.parse_args()
    if not args.verify_http and not args.run:
        parser.error("Select --verify-http or --run")
    if args.run and not args.port:
        parser.error("--run requires --port")
    manifest = _load_manifest(args.manifest)
    health = _backend_health(manifest)
    if args.controlled_em1_test and (
            not args.run or os.getenv("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") != "1"
            or health.get("physical_test_transmit_enabled") is not True):
        raise SystemExit("Controlled EM1 test requires explicit backend and Gateway host gates")
    session = _administrator_session()
    if args.verify_http:
        _verify_http(session, manifest)
        print("Gateway HTTP possession verified; Activate this device in Device Management.")
        if not args.run:
            return
    if args.run:
        logging.basicConfig(level=logging.INFO,
                            format="%(levelname)s %(name)s: %(message)s")
        _check_active(session, manifest)
        status_bridge.BASE_URL = BASE_URL
        status_bridge.ASSISTANCE_API_URL = BASE_URL + "/assistance-requests"
        status_bridge.OCCUPANCY_API_URL = BASE_URL + "/api/occupancy/events"
        status_bridge.HEARTBEAT_API_URL = BASE_URL + "/api/gateway/devices"
        status_bridge.DEVICES = {manifest["room_number"]: {
            "room_id": manifest["room_id"], "device_id": manifest["device_id"],
            "device_key": manifest["http_key"]}}
        device = BridgeDevice(manifest["device_id"], manifest["http_key"],
                              manifest["radio_address"])
        transport = _open_gateway(args.port, controlled=args.controlled_em1_test)
        runtime = EmergencyBridge(transport=transport, devices=[device],
            api=GatewayHttpClient(BASE_URL), status_handler=status_bridge.process_message,
            em1_enabled=args.controlled_em1_test,
            physical_test_enabled=args.controlled_em1_test)
        try:
            runtime.start()
            print("Gateway Bridge running; Ctrl+C to stop.")
            while not runtime.stop_event.wait(1):
                pass
        finally:
            runtime.stop()


if __name__ == "__main__":
    main()
