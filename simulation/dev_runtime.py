"""Three-process development simulator: no Flask server and no serial device."""

import hashlib
import json
import os
from pathlib import Path

import requests

from api.gateway import bridge
from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from database import create_app
from simulation.development import _http_key, load_manifest, manifest_path
from simulation.emergency import SimulatedGateway, SimulatedNode


def _base_url():
    url = (os.getenv("BACKEND_URL") or os.getenv("BACKEND_API_URL") or "").rstrip("/")
    if url not in ("http://127.0.0.1:5000", "http://localhost:5000"):
        raise ValueError("Development EM1 simulator requires the loopback backend on port 5000")
    return url


def _state_directory(manifest):
    root = Path(os.getenv("EM1_DEV_STATE_PATH", ".simulator/em1-development-state")).resolve()
    marker = root / "pairing.json"
    expected = {"database_identity": manifest["database_identity"],
                "provisioning_sha256": hashlib.sha256(manifest_path().read_bytes()).hexdigest()}
    if root.exists():
        if not marker.is_file() or json.loads(marker.read_text(encoding="utf-8")) != expected:
            raise ValueError("Simulator state does not match the development database and keys")
    else:
        root.mkdir(parents=True)
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
    return root


def run(status_class, interval_seconds):
    app = create_app()
    if app.testing:
        raise ValueError("Development simulator requires the normal backend configuration")
    manifest = load_manifest(app)
    base_url = _base_url()
    response = requests.get(base_url + "/api/em1/development-health", timeout=3)
    digest = hashlib.sha256(manifest_path().read_bytes()).hexdigest()
    if (response.status_code != 200 or response.json().get("mode") != "development_simulation"
            or response.json().get("provisioning_sha256") != digest):
        raise RuntimeError("Development backend and simulator provisioning do not match")
    root = _state_directory(manifest)
    entries = manifest["nodes"]
    nodes = {row["room_number"]: SimulatedNode(
        row["device_id"], row["radio_address"], row["radio_key_id"],
        bytes.fromhex(row["radio_key"]), root / f"node-{row['device_id']}.json")
        for row in entries}
    if len(nodes) != len(entries):
        raise ValueError("Duplicate simulated room number")
    credentials = {row["device_id"]: _http_key(row["room_number"], row["device_id"], app)
                   for row in entries}
    devices = [BridgeDevice(row["device_id"], credentials[row["device_id"]],
                            row["radio_address"]) for row in entries]
    transport = SimulatedGateway(list(nodes.values()))
    old_devices = bridge.DEVICES.copy()
    old_urls = (bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL,
                bridge.HEARTBEAT_API_URL)
    bridge.DEVICES.clear()
    for row in entries:
        bridge.DEVICES[row["room_number"]] = {
            "room_id": row["room_id"], "device_id": row["device_id"],
            "device_key": credentials[row["device_id"]]}
    bridge.ASSISTANCE_API_URL = base_url + "/assistance-requests"
    bridge.OCCUPANCY_API_URL = base_url + "/api/occupancy/events"
    bridge.HEARTBEAT_API_URL = base_url + "/api/gateway/devices"

    def status_line(line):
        fields = line.split("|")
        node = nodes[fields[2]]
        if node.online:
            node.occupancy = fields[3]
            node.assistance = fields[4]
            fields[-1] = "1" if node.alarm else "0"
            transport.emit("|".join(fields).encode("ascii"))

    statuses = {number: {"occupancy": "AVAILABLE", "assistance": "NONE", "emergency": "0"}
                for number in nodes}
    upstream = status_class(statuses, status_line, interval_seconds)
    runtime = None
    try:
        runtime = EmergencyBridge(transport=transport, devices=devices,
            api=GatewayHttpClient(base_url), status_handler=bridge.process_message,
            em1_enabled=True).start()
        upstream.start_all()
        print("Development EM1 simulator connected to", base_url)
        print("status | occupied/available/help/clear ROOM | online/offline ROOM | button ROOM | restart ROOM")
        print("drop ALERT/STOP/ACK/REPORT_RECEIPT | reject-stop ROOM | delay SECONDS | duplicate on/off")
        print("ack-first on/off | bridge-restart | quit")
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
                    for number, node in nodes.items():
                        print(number, node.device_id, "online", node.online,
                              "alarm", node.alarm, "active", node.state["active"])
                elif action == "drop":
                    if parts[1] not in ("ALERT", "STOP", "ACK", "REPORT_RECEIPT"):
                        raise ValueError("Unsupported frame kind")
                    transport.drop.add(parts[1])
                elif action == "delay":
                    seconds = float(parts[1])
                    if not 0 <= seconds <= 60:
                        raise ValueError("Delay must be 0–60 seconds")
                    transport.delay = seconds
                elif action in ("duplicate", "ack-first"):
                    if parts[1] not in ("on", "off"):
                        raise ValueError("Choose on or off")
                    setattr(transport, "duplicate" if action == "duplicate" else "ack_before_tx",
                            parts[1] == "on")
                elif action == "bridge-restart":
                    runtime.stop()
                    transport = SimulatedGateway(list(nodes.values()))
                    runtime = EmergencyBridge(transport=transport, devices=devices,
                        api=GatewayHttpClient(base_url), status_handler=bridge.process_message,
                        em1_enabled=True).start()
                else:
                    node = nodes[parts[1]]
                    room = parts[1]
                    if action in ("occupied", "available", "help", "clear"):
                        field = "occupancy" if action in ("occupied", "available") else "assistance"
                        value = {"occupied": "OCCUPIED", "available": "AVAILABLE",
                                 "help": "REQUESTED", "clear": "NONE"}[action]
                        upstream.update_node(room, field, value)
                    elif action in ("online", "offline"):
                        node.online = action == "online"
                        (upstream.resume_node if node.online else upstream.pause_node)(room)
                    elif action == "button":
                        node.press_button()
                    elif action == "reject-stop":
                        node.reject_next_stop()
                    elif action == "restart":
                        row = next(row for row in entries if row["room_number"] == room)
                        replacement = SimulatedNode(row["device_id"], row["radio_address"],
                            row["radio_key_id"], bytes.fromhex(row["radio_key"]),
                            root / f"node-{row['device_id']}.json")
                        nodes[room] = replacement
                        transport.nodes[replacement.address] = replacement
                    else:
                        raise ValueError("Unknown command")
            except (IndexError, KeyError, ValueError) as error:
                print("Simulator command rejected:", error)
    finally:
        upstream.stop_all()
        if runtime is not None:
            runtime.stop()
        bridge.DEVICES.clear()
        bridge.DEVICES.update(old_devices)
        bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL, bridge.HEARTBEAT_API_URL = old_urls
