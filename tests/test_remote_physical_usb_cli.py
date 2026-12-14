"""Remote USB CLI uses only authenticated loopback APIs and local serial."""

import sys

from tools import provision_physical_node as installer


def test_remote_usb_cli_does_not_open_a_local_database(monkeypatch, tmp_path):
    manifest = tmp_path / "physical-gateway-TEST.json"
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".simulator").mkdir()
    manifest = tmp_path / ".simulator" / manifest.name
    monkeypatch.setattr(sys, "argv", ["provision_physical_node", "--remote-usb",
        "--database-name", "testdb", "--device-id", "TEST", "--port", "TEST-USB",
        "--manifest", str(manifest)])
    monkeypatch.setattr(installer, "create_app", lambda: (_ for _ in ()).throw(
        AssertionError("Remote mode must not initialize PostgreSQL")))
    monkeypatch.setattr("builtins.input", lambda _prompt: "admin")
    monkeypatch.setattr(installer.getpass, "getpass", lambda _prompt: "password")
    health = {"mode": "development_simulation_dynamic",
              "database_identity": {"database": "testdb", "port": 5432},
              "agent_sha256": "f" * 64, "physical_test_prep_enabled": True}

    class Response:
        status_code = 200

        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    class Session:
        def __init__(self):
            self.headers = {}

        def get(self, url, **_kwargs):
            return Response(health if url.endswith("development-health") else
                            {"physical_onboarding_enabled": True})

    monkeypatch.setattr(installer.requests, "Session", Session)
    calls = []

    def post(_session, path, *, body, headers=None):
        calls.append((path, body))
        if path == "/api/auth/login":
            return {"user": {"role_name": "ADMIN", "user_id": 1},
                    "access_token": "test-token"}
        if path == "/devices/TEST/physical-remote-usb-material":
            return {"device_id": "TEST", "room_id": 1, "room_number": "201",
                    "address": 6, "key_id": 1, "radio_key_hex": "a" * 64,
                    "http_key": "h" * 48, "enrollment_id": 9, "stage": "STAGED",
                    "previous_key_id": 0, "previous_radio_key_hex": None,
                    "database_identity": health["database_identity"],
                    "agent_sha256": health["agent_sha256"]}
        if path.endswith("/challenges"):
            return {"challenge_id": "challenge", "nonce_hex": "b" * 64}
        if path.endswith("/proofs"):
            return {"verified": True}
        return {}

    monkeypatch.setattr(installer, "_post", post)
    identities = iter((None, {"device_id": "TEST", "room_number": "201",
                            "address": 6, "key_ids": [1, 0], "state": "IDLE"}))
    monkeypatch.setattr(installer, "_query", lambda _node: next(identities))

    class Node:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def write(self, _data):
            pass

        def readline(self):
            return b"EM1I|OK\n" if not hasattr(self, "proved") else b"EM1P|" + b"0" * 64

    first, second = Node(), Node()
    second.proved = True
    opened = iter((first, second))
    monkeypatch.setattr(installer, "_serial_port", lambda _port: next(opened))
    monkeypatch.setattr(installer, "_write_private_manifest", lambda path, data: path)
    installer.main()
    assert any(path.endswith("/configuration") for path, _ in calls)
    assert any(path.endswith("/proofs") for path, _ in calls)
