"""Explicit local-only simulator harness using the actual Flask gateway routes."""

import base64
import json
import logging
import os
import secrets
import socket
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from flask_jwt_extended import create_access_token
from flask_migrate import upgrade
from sqlalchemy import URL
from sqlalchemy.engine import make_url
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.serving import make_server

from api import register_blueprints
from api.gateway import bridge
from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from database import create_app
from database.extensions import db
from database.models.emergency_broadcast import EmergencyRadioKeyVersion
from database.models.role import Role
from database.models.room import Room
from database.models.room_device import RoomDevice
from database.models.user import User
from database.models.user_session import UserSession
from services.emergency_command.publication import publish_em1
from services.errors import ServiceError
from services.security.device_auth import hash_device_key
from simulation.emergency import SimulatedGateway, SimulatedNode
from simulation.isolation import verify_desktop_isolation
from simulation.routes import simulator_publication_bp


@contextmanager
def _dispose_failed_setup():
    try:
        yield
    except Exception:
        db.session.rollback()
        db.engine.dispose()
        raise


def run(storage, *, network=False, initialize=False, port=5001):
    from node_simulator import NodeSimulator

    original_devices = bridge.DEVICES.copy()
    original_urls = (bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL,
                     bridge.HEARTBEAT_API_URL)

    root = Path(storage).resolve()
    if network:
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("Desktop simulator port must be 1024–65535")
        # Fail before touching the isolated database or global Bridge state
        # when a desktop harness already owns this loopback listener.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
        admin_password = os.getenv("EM1_SIM_ADMIN_PASSWORD", "")
        jwt_secret = os.getenv("EM1_SIM_JWT_SECRET", "")
        if len(admin_password) < 12 or len(jwt_secret) < 32:
            raise ValueError("Set a test administrator password (12+ characters) and JWT secret (32+ characters)")
        pg_url, config = verify_desktop_isolation(root, initialize=initialize)
    else:
        if initialize:
            raise ValueError("Database initialization is only for the desktop simulator")
        root.mkdir(parents=True, exist_ok=True)
        config_path = root / "dummy-provisioning.json"
        if not config_path.exists():
            if any(root.iterdir()):
                raise ValueError("Use an empty isolated simulator directory")
            config_path.write_text(json.dumps([{ "id": f"EM-SIM-{i}", "address": i,
                "radio": secrets.token_hex(32), "http": secrets.token_hex(32)} for i in range(1, 6)]))
        config = json.loads(config_path.read_text())
        pg_url = os.getenv("EM1_SIM_POSTGRES_URL")
        database_name = os.getenv("EM1_SIM_POSTGRES_DB")
        if database_name and not pg_url:
            values = dotenv_values(".env")
            pg_url = URL.create("postgresql+psycopg", username=values["DB_USER"],
                password=values["DB_PASSWORD"], host=values["DB_HOST"],
                port=int(values["DB_PORT"]), database=database_name)
        if pg_url:
            parsed = make_url(pg_url)
            if (parsed.get_backend_name() != "postgresql"
                    or not parsed.database.startswith(("em1_sim_", "phase7832_races_em523_"))
                    or os.getenv("EM1_SIM_POSTGRES_ISOLATED") != "1"):
                raise ValueError("EM1_SIM_POSTGRES_URL must identify an explicitly isolated em1_sim_ database")
    nodes = [SimulatedNode(c["id"], c["address"], 1, bytes.fromhex(c["radio"]),
                          root / f"node-{c['address']}.json") for c in config]

    class Keys:
        def get_key(self, device_id, key_id):
            return next((n.get_key(device_id, key_id) for n in nodes
                         if n.device_id == device_id), None)

    app = create_app({"TESTING": True, "EM1_SIMULATION_API_ENABLED": True,
        "SQLALCHEMY_DATABASE_URI": pg_url or "sqlite:///" + (root / "backend.sqlite").as_posix(),
        "JWT_SECRET_KEY": jwt_secret if network else secrets.token_hex(32),
        "RATELIMIT_ENABLED": network,
        "DEVICE_API_KEY_HASHES": {c["id"]: hash_device_key(c["http"]) for c in config},
        "DEVICE_PROVISIONING_API_ENABLED": False,
        "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": False,
        "DEVICE_PROVISIONING_SECRET_DIR": "",
        "EM1_RADIO_KEY_PROVIDER": Keys(), "EM1_CLAIM_DERIVATION_KEY": secrets.token_bytes(32),
        "EM1_DESKTOP_HARNESS_ACTIVE": network,
        "EM1_DESKTOP_HARNESS_OWNER_VERIFIED": network})
    register_blueprints(app)
    if network:
        app.register_blueprint(simulator_publication_bp)
    with app.app_context(), _dispose_failed_setup():
        if pg_url:
            # Alembic's env.py applies logging.fileConfig globally. Restore
            # the hosting process's log handlers after in-process migration.
            root_logger = logging.getLogger()
            root_logging = (list(root_logger.handlers), root_logger.level)
            prior_loggers = {
                name: (list(logger.handlers), logger.level, logger.propagate, logger.disabled)
                for name, logger in logging.Logger.manager.loggerDict.items()
                if isinstance(logger, logging.Logger)
            }
            try:
                upgrade(directory="migrations", revision="head")
            finally:
                root_logger.handlers = root_logging[0]
                root_logger.setLevel(root_logging[1])
                for name, state in prior_loggers.items():
                    logger = logging.getLogger(name)
                    logger.handlers, logger.level, logger.propagate, logger.disabled = state
        else:
            db.create_all()
        role = db.session.query(Role).filter_by(role_name="ADMIN").first()
        if role is None:
            role = Role(role_name="ADMIN")
            db.session.add(role)
            db.session.flush()
        admin_name = "sim-desktop-admin" if network else "sim-admin"
        actor = db.session.query(User).filter_by(username=admin_name).first()
        if actor is None:
            actor = User(username=admin_name,
                         password=generate_password_hash(admin_password) if network
                         else "disabled-simulator-login",
                         role_id=role.role_id, status="ACTIVE")
            db.session.add(actor)
        elif network and (actor.role_id != role.role_id or actor.status != "ACTIVE"
                          or not check_password_hash(actor.password, admin_password)):
            raise ValueError("Test administrator identity or password does not match stored setup")
        for c in config:
            device = db.session.get(RoomDevice, c["id"])
            if device is None:
                room = Room(room_number=str(c["address"]), room_name="Isolated simulator room",
                            occupancy_status="AVAILABLE", is_active=True)
                db.session.add(room)
                db.session.flush()
                device = RoomDevice(device_id=c["id"], device_code=c["id"],
                    room_id=room.room_id, registration_status="REGISTERED",
                    radio_address=c["address"], radio_key_id=1)
                db.session.add(device)
                db.session.flush()
                db.session.add(EmergencyRadioKeyVersion(device_id=c["id"], key_id=1, state="ACTIVE"))
            elif network and (device.radio_address != c["address"] or device.radio_key_id != 1
                              or device.registration_status != "REGISTERED"
                              or device.room is None or not device.room.is_active
                              or device.room.room_number != str(c["address"])
                              or (db.session.get(EmergencyRadioKeyVersion,
                                                 (c["id"], 1)) is None)
                              or db.session.get(EmergencyRadioKeyVersion,
                                                (c["id"], 1)).state != "ACTIVE"):
                raise ValueError("Stored simulator device identity or radio provisioning changed")
        db.session.commit()
        actor = db.session.query(User).filter_by(username=admin_name).one()
        actor_id = actor.user_id
        session = UserSession(user_id=actor.user_id,
                              expires_at=datetime.now(UTC) + timedelta(hours=8))
        db.session.add(session)
        db.session.flush()
        admin_token = create_access_token(identity=str(actor.user_id),
                                          additional_claims={"sid": session.session_id})
        db.session.commit()

    for c in config:
        with app.app_context():
            device = db.session.get(RoomDevice, c["id"])
            bridge.DEVICES[str(c["address"])] = {"room_id": device.room_id,
                "device_id": c["id"], "device_key": c["http"]}

    class LocalResponse:
        def __init__(self, response):
            self.status_code = response.status_code
            self.payload = response.json
            self.text = "Local simulator request failed"

        def json(self):
            return self.payload

        def raise_for_status(self):
            if self.status_code >= 400:
                import requests
                raise requests.HTTPError(response=self)

    import threading
    http_lock = threading.Lock()

    def request(method, url, **kwargs):
        with http_lock, app.test_client() as client:
            parsed = urlsplit(url)
            return LocalResponse(client.open(parsed.path, method=method,
                query_string=parsed.query, headers=kwargs.get("headers"), json=kwargs.get("json")))

    original_post = bridge.requests.post
    base_url = f"http://127.0.0.1:{port}"
    if network:
        bridge.ASSISTANCE_API_URL = f"{base_url}/assistance-requests"
        bridge.OCCUPANCY_API_URL = f"{base_url}/api/occupancy/events"
        bridge.HEARTBEAT_API_URL = f"{base_url}/api/gateway/devices"
    else:
        # The standalone console continues to use local Flask calls only.
        bridge.requests.post = lambda url, **kwargs: request("POST", url, **kwargs)
    transport = SimulatedGateway(nodes)
    devices = [BridgeDevice(c["id"], c["http"], c["address"]) for c in config]

    def start_runtime():
        return EmergencyBridge(transport=transport, devices=devices,
            api=GatewayHttpClient(base_url) if network else
                GatewayHttpClient("http://isolated.invalid", request=request),
            status_handler=bridge.process_message, em1_enabled=True).start()

    server = None
    server_thread = None
    runtime = None
    upstream = None
    try:
        if network:
            import threading
            server = make_server("127.0.0.1", port, app.wsgi_app, threaded=True)
            server_thread = threading.Thread(target=server.serve_forever,
                                             name="em1-desktop-http", daemon=True)
            server_thread.start()
            import requests
            response = requests.get(f"{base_url}/api/auth/verify", timeout=3)
            if response.status_code != 401:
                raise RuntimeError("Isolated backend readiness check failed")
        runtime = start_runtime()
        status_nodes = {str(n.address): {"occupancy": "AVAILABLE", "assistance": "NONE", "emergency": "0"}
                        for n in nodes}
        def forward_status(line):
            fields = line.split("|")
            node = transport.nodes[int(fields[2])]
            if node.online:
                fields[-1] = "1" if node.alarm else "0"
                transport.emit("|".join(fields).encode())

        upstream = NodeSimulator(status_nodes, forward_status, 30)
        upstream.start_all()
    except Exception:
        if upstream is not None:
            upstream.stop_all()
        if runtime is not None:
            runtime.stop()
        if server is not None:
            server.shutdown()
            server.server_close()
        if server_thread is not None:
            server_thread.join(timeout=3)
        bridge.requests.post = original_post
        bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL, bridge.HEARTBEAT_API_URL = original_urls
        bridge.DEVICES.clear()
        bridge.DEVICES.update(original_devices)
        with app.app_context():
            db.engine.dispose()
        raise
    print("Isolated EM1 simulator. " +
          (f"Desktop REST and Socket.IO: {base_url} (loopback only)." if network
           else "No network server or physical serial port is used."))
    print("status | online/offline N | occupied/available/help/clear N | button N | restart N")
    print("drop ALERT/STOP/ACK/REPORT_RECEIPT | reject-stop N | delay SECONDS | duplicate on/off | ack-first on/off | bridge-restart")
    print("inject BASE64 (signed frame, useful for stale/tampered tests) | quit")
    print("publish 1,2 | detail BID | resolve BID TID | resolve-all BID | cancel BID TID | recover CID")
    print("hold BID VERSION | resume BID VERSION | correction BID VERSION")
    try:
        while True:
            parts = input("sim> ").split()
            if not parts:
                continue
            command = parts[0]
            if command == "quit":
                break
            try:
                if command == "status":
                    for n in nodes:
                        print(n.device_id, "online", n.online, "alarm", n.alarm,
                              "alert", n.state["active"], "pending reports", len(n.state["pending"]))
                elif command == "drop":
                    transport.drop.add(parts[1])
                elif command == "delay":
                    delay = float(parts[1])
                    if not 0 <= delay <= 60:
                        raise ValueError("Delay must be 0–60 seconds")
                    transport.delay = delay
                elif command == "duplicate":
                    transport.duplicate = parts[1] == "on"
                elif command == "ack-first":
                    transport.ack_before_tx = parts[1] == "on"
                elif command == "inject":
                    from services.emergency_protocol.serial import encode_frame_envelope
                    transport.write(encode_frame_envelope("TX", base64.b64decode(parts[1], validate=True)))
                elif command == "bridge-restart":
                    runtime.stop()
                    transport = SimulatedGateway(nodes)
                    runtime = start_runtime()
                elif command == "publish":
                    selected = [int(value) for value in parts[1].split(",")]
                    if not selected or any(not 1 <= value <= 5 for value in selected):
                        raise ValueError("Select nodes 1–5")
                    with http_lock, app.app_context():
                        room_ids = [db.session.get(RoomDevice, config[value - 1]["id"]).room_id
                                    for value in selected]
                        broadcast = publish_em1(message_text="Simulator emergency",
                            target_room_ids=room_ids, actor_id=actor_id,
                            idempotency_key=secrets.token_hex(16), key_provider=Keys())
                        print("Broadcast", broadcast.broadcast_id,
                              "targets", [(t.target_id, t.recipient_device_id) for t in broadcast.targets])
                elif command == "recover":
                    with http_lock, app.test_client() as local:
                        response = local.post(f"/api/admin/em1/commands/{int(parts[1])}/recover",
                            json={"reason": "Manual simulator STOP recovery"},
                            headers={"Authorization": f"Bearer {admin_token}",
                                     "Idempotency-Key": secrets.token_hex(16)})
                    print("HTTP", response.status_code, response.json)
                elif command in ("detail", "resolve", "resolve-all", "cancel", "hold", "resume", "correction"):
                    bid = int(parts[1])
                    if command == "detail":
                        suffix, body = "", None
                    elif command == "resolve-all":
                        suffix, body = "/resolve-all", {"reason": "Manual simulator test"}
                    elif command in ("resolve", "cancel"):
                        suffix = f"/targets/{int(parts[2])}/{command}"
                        body = {"reason": "Manual simulator test"}
                    else:
                        suffix = "/prepare-correction" if command == "correction" else f"/{command}"
                        body = {"reason": "Manual simulator test", "expected_version": int(parts[2])}
                    with http_lock, app.test_client() as local:
                        response = local.open(f"/api/admin/em1/broadcasts/{bid}{suffix}",
                            method="GET" if command == "detail" else "POST", json=body,
                            headers={"Authorization": f"Bearer {admin_token}",
                                     "Idempotency-Key": secrets.token_hex(16)})
                    print("HTTP", response.status_code, response.json)
                else:
                    index = int(parts[1]) - 1
                    if not 0 <= index < len(nodes):
                        raise ValueError("Select node 1–5")
                    node = nodes[index]
                    room = str(node.address)
                    if command in ("online", "offline"):
                        node.online = command == "online"
                        (upstream.resume_node if node.online else upstream.pause_node)(room)
                    elif command == "button":
                        upstream.update_node(room, "assistance", node.press_button())
                    elif command == "reject-stop":
                        node.reject_next_stop()
                    elif command == "restart":
                        c = config[index]
                        nodes[index] = SimulatedNode(c["id"], c["address"], 1,
                            bytes.fromhex(c["radio"]), node.path)
                        transport.nodes[node.address] = nodes[index]
                    elif command in ("occupied", "available", "help", "clear"):
                        field = "occupancy" if command in ("occupied", "available") else "assistance"
                        value = {"occupied": "OCCUPIED", "available": "AVAILABLE",
                                 "help": "REQUESTED", "clear": "NONE"}[command]
                        if field == "assistance":
                            node.assistance = value
                        setattr(node, field, value)
                        upstream.update_node(room, field, value)
                    else:
                        print("Unknown command")
            except (ValueError, IndexError, ServiceError) as error:
                with app.app_context():
                    db.session.rollback()
                print(f"Simulator command rejected: {error}")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        upstream.stop_all()
        runtime.stop()
        if server is not None:
            server.shutdown()
            server.server_close()
        if server_thread is not None:
            server_thread.join(timeout=3)
        bridge.requests.post = original_post
        bridge.ASSISTANCE_API_URL, bridge.OCCUPANCY_API_URL, bridge.HEARTBEAT_API_URL = original_urls
        bridge.DEVICES.clear()
        bridge.DEVICES.update(original_devices)
        with app.app_context():
            db.engine.dispose()
