"""Device Management provisioning contracts on the isolated application fixture."""

from datetime import UTC, datetime, timedelta

from flasgger import Swagger
from sqlalchemy import select

from database.extensions import db
from database.models.device_provisioning import DeviceEnrollmentChallenge
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.device.provisioning_secrets import (
    DirectoryEnrollmentSecrets,
    EnrollmentRadioKeyProvider,
)
from services.device.provisioning_verification import proof_for_testing
from services.security.device_auth import authenticate_device_key, hash_device_key


def _device(app, device_id="PROV-API-1"):
    with app.app_context():
        room = Room(room_number="PROV-API", room_name="Provisioning test",
                    occupancy_status="AVAILABLE", is_active=True)
        db.session.add(room)
        db.session.flush()
        db.session.add(RoomDevice(device_id=device_id, device_code=device_id,
                                  room_id=room.room_id, registration_status="PENDING"))
        db.session.commit()
        return room.room_id


def _enable(app, tmp_path):
    store = DirectoryEnrollmentSecrets(tmp_path / "private")
    app.config.update(DEVICE_PROVISIONING_API_ENABLED=True,
                      DEVICE_DYNAMIC_CREDENTIALS_ENABLED=True,
                      DEVICE_PROVISIONING_SECRET_DIR=str(tmp_path / "private"),
                      EM1_RADIO_KEY_PROVIDER=EnrollmentRadioKeyProvider(store))


def _enroll(client, device_id="PROV-API-1", key="first"):
    return client.post(f"/devices/{device_id}/enrollments",
                       json={"device_kind": "SIMULATED"},
                       headers={"Idempotency-Key": key})


def _proof(client, app, device_id, enrollment_id, purpose):
    base = f"/devices/{device_id}/enrollments/{enrollment_id}"
    challenge = client.post(base + "/challenges", json={"purpose": purpose})
    assert challenge.status_code == 200
    payload = challenge.json
    with app.app_context():
        from database.models.device_provisioning import DeviceEnrollment

        enrollment = db.session.get(DeviceEnrollment, enrollment_id)
        material = DirectoryEnrollmentSecrets(app.config["DEVICE_PROVISIONING_SECRET_DIR"]).get(
            enrollment.secret_ref)
    proof = proof_for_testing(material, device_id=device_id, enrollment_id=enrollment_id,
                              purpose=purpose, nonce_hex=payload["nonce_hex"])
    body = {"challenge_id": payload["challenge_id"],
            "nonce_hex": payload["nonce_hex"], "proof_hex": proof}
    result = client.post(base + "/proofs", json=body)
    assert result.status_code == 200 and result.json["verified"] is True
    assert client.post(base + "/proofs", json=body).status_code == 409


def test_physical_api_requires_prep_and_both_possession_proofs(app, client, tmp_path):
    _device(app, "PHYS-API-1")
    _enable(app, tmp_path)
    path = "/devices/PHYS-API-1"
    request = {"device_kind": "PHYSICAL"}
    headers = {"Idempotency-Key": "physical-one"}
    assert client.post(path + "/enrollments", json=request,
                       headers=headers).status_code == 409
    app.config["EM1_PHYSICAL_TEST_PREP_ENABLED"] = True
    first = client.post(path + "/enrollments", json=request, headers=headers)
    assert first.status_code == 200 and first.json["stage"] == "STAGED"
    enrollment_id = first.json["enrollment_id"]
    base = path + f"/enrollments/{enrollment_id}"
    assert client.post(base + "/configuration",
                       json={"reference": "usb-nano-test"}).status_code == 200
    assert client.post(base + "/activate", json={}).status_code == 409
    _proof(client, app, "PHYS-API-1", enrollment_id, "RADIO")
    assert client.post(base + "/activate", json={}).status_code == 409
    _proof(client, app, "PHYS-API-1", enrollment_id, "HTTP")
    assert client.post(base + "/activate", json={}).status_code == 200
    status = client.get(path + "/provisioning").json
    assert status["device_kind"] == "PHYSICAL"
    assert status["verification"] == {"http": True, "radio": True}
    assert "PHYSICAL_TEST_TRANSMIT_DISABLED" in status["missing_requirements"]


def test_api_gate_authorization_and_complete_enrollment(app, client, unauthenticated_client,
                                                         tmp_path):
    _device(app)
    assert client.get("/devices/PROV-API-1/provisioning").status_code == 503
    _enable(app, tmp_path)
    assert unauthenticated_client.get("/devices/PROV-API-1/provisioning").status_code == 401
    assert unauthenticated_client.post("/devices/PROV-API-1/enrollments",
                                       json={"device_kind": "SIMULATED"}).status_code == 401
    assert _enroll(client).status_code == 200
    first = _enroll(client).json
    assert first["stage"] == "STAGED"
    assert _enroll(client).json["enrollment_id"] == first["enrollment_id"]
    assert _enroll(client, key="second").status_code == 409
    assert client.patch("/devices/PROV-API-1",
                        json={"registration_status": "REGISTERED"}).status_code == 409
    base = f"/devices/PROV-API-1/enrollments/{first['enrollment_id']}"
    assert client.post(base + "/activate", json={}).status_code == 409
    issued = client.post(base + "/configuration",
                         json={"reference": "trusted-simulator-test"})
    assert issued.status_code == 200
    assert datetime.fromisoformat(issued.json["configuration_issued_at"]).tzinfo is not None
    _proof(client, app, "PROV-API-1", first["enrollment_id"], "HTTP")
    _proof(client, app, "PROV-API-1", first["enrollment_id"], "RADIO")
    assert client.post(base + "/activate", json={}).status_code == 200
    assert client.post(base + "/activate", json={}).status_code == 200
    status = client.get("/devices/PROV-API-1/provisioning")
    assert status.status_code == 200
    assert status.json["enrollment_stage"] == "ACTIVE"
    assert status.json["verification"] == {"http": True, "radio": True}
    assert status.json["active_http_version"] == 1
    for field in ("configuration_issued_at", "http_verified_at", "radio_verified_at",
                  "verified_at", "activated_at"):
        assert datetime.fromisoformat(status.json["enrollment"][field]).tzinfo is not None
    assert "http_key" not in str(status.json)
    with app.app_context():
        from database.models.device_provisioning import DeviceEnrollment

        row = db.session.get(DeviceEnrollment, first["enrollment_id"])
        material = DirectoryEnrollmentSecrets(app.config["DEVICE_PROVISIONING_SECRET_DIR"]).get(
            row.secret_ref)
        assert authenticate_device_key("PROV-API-1", material.http_key) is not None
        assert material.http_key not in str(status.json)
        assert material.radio_key.hex() not in str(status.json)
    rotated = client.post("/devices/PROV-API-1/credentials/rotate", json={},
                          headers={"Idempotency-Key": "rotate-1"})
    assert rotated.status_code == 200
    assert rotated.json["http_version"] == 2
    with app.app_context():
        assert authenticate_device_key("PROV-API-1", material.http_key) is not None
    rotated_base = f"/devices/PROV-API-1/enrollments/{rotated.json['enrollment_id']}"
    assert client.post(rotated_base + "/configuration",
                       json={"reference": "rotation-test"}).status_code == 200
    _proof(client, app, "PROV-API-1", rotated.json["enrollment_id"], "HTTP")
    _proof(client, app, "PROV-API-1", rotated.json["enrollment_id"], "RADIO")
    assert client.post(rotated_base + "/activate", json={}).status_code == 200
    with app.app_context():
        row = db.session.get(DeviceEnrollment, rotated.json["enrollment_id"])
        new_material = DirectoryEnrollmentSecrets(app.config["DEVICE_PROVISIONING_SECRET_DIR"]).get(
            row.secret_ref)
        assert authenticate_device_key("PROV-API-1", material.http_key) is None
        assert authenticate_device_key("PROV-API-1", new_material.http_key) is not None
    assert client.post("/devices/PROV-API-1/credentials/revoke",
                       json={"reason": "test revocation"}).status_code == 200
    with app.app_context():
        assert authenticate_device_key("PROV-API-1", new_material.http_key) is None


def test_cancellation_recovery_and_proof_restrictions(app, client, tmp_path):
    _enable(app, tmp_path)
    _device(app)
    first = _enroll(client).json
    base = f"/devices/PROV-API-1/enrollments/{first['enrollment_id']}"
    with app.app_context():
        from database.models.device_provisioning import DeviceEnrollment

        enrollment = db.session.get(DeviceEnrollment, first["enrollment_id"])
        DirectoryEnrollmentSecrets(app.config["DEVICE_PROVISIONING_SECRET_DIR"])._path(
            enrollment.secret_ref).unlink()
    status = client.get("/devices/PROV-API-1/provisioning").json
    assert "SECRET_BUNDLE_UNAVAILABLE" in status["missing_requirements"]
    assert client.post(base + "/configuration", json={"reference": "sim"}).status_code == 409
    assert client.post(base + "/cancel", json={"reason": "abandoned test"}).status_code == 200
    assert client.post(base + "/cancel", json={"reason": "abandoned test"}).status_code == 200
    second = _enroll(client, key="replacement").json
    assert second["radio_address"] == first["radio_address"]
    assert second["radio_key_id"] == first["radio_key_id"] + 1
    assert second["http_version"] == first["http_version"] + 1
    assert _enroll(client).json["stage"] == "CANCELLED"
    second_base = f"/devices/PROV-API-1/enrollments/{second['enrollment_id']}"
    assert client.post(second_base + "/configuration", json={"reference": "sim"}).status_code == 200
    challenge = client.post(second_base + "/challenges", json={"purpose": "HTTP"}).json
    bad = {"challenge_id": challenge["challenge_id"],
           "nonce_hex": challenge["nonce_hex"], "proof_hex": "0" * 64}
    other = client.post(f"/devices/OTHER/enrollments/{second['enrollment_id']}/proofs", json=bad)
    assert other.status_code == 404
    for _ in range(3):
        assert client.post(second_base + "/proofs", json=bad).json["verified"] is False
    assert client.post(second_base + "/proofs", json=bad).status_code == 409
    expired = client.post(second_base + "/challenges", json={"purpose": "HTTP"}).json
    with app.app_context():
        row = db.session.scalar(select(DeviceEnrollmentChallenge).where(
            DeviceEnrollmentChallenge.challenge_id == expired["challenge_id"]))
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.session.commit()
    response = client.post(second_base + "/proofs", json={
        "challenge_id": expired["challenge_id"], "nonce_hex": expired["nonce_hex"],
        "proof_hex": "0" * 64})
    assert response.json == {"verified": False, "reason": "EXPIRED"}


def test_legacy_fallback_and_staged_block(app, client, tmp_path):
    room_id = _device(app)
    with app.app_context():
        device = db.session.get(RoomDevice, "PROV-API-1")
        device.registration_status = "REGISTERED"
        db.session.commit()
    old = "legacy-development-test-device-key"
    app.config["DEVICE_API_KEY_HASHES"]["PROV-API-1"] = hash_device_key(old)
    with app.app_context():
        assert authenticate_device_key("PROV-API-1", old) is not None
    _enable(app, tmp_path)
    with app.app_context():
        assert authenticate_device_key("PROV-API-1", old) is not None
    assert _enroll(client).status_code == 200
    with app.app_context():
        assert authenticate_device_key("PROV-API-1", old) is None
    assert client.get("/devices/PROV-API-1/provisioning").json["room"]["room_id"] == room_id


def test_provisioning_swagger_contracts_parse(app):
    Swagger(app)
    response = app.test_client().get("/apispec_1.json")
    assert response.status_code == 200
    paths = response.json["paths"]
    assert "/devices/{device_id}/provisioning" in paths
    assert "/devices/{device_id}/enrollments/{enrollment_id}/proofs" in paths
    assert paths["/devices/{device_id}/enrollments/{enrollment_id}/proofs"]["post"]["security"] == []


def test_new_registration_is_pending_and_requires_verified_activation(app, client, tmp_path):
    _enable(app, tmp_path)
    with app.app_context():
        room = Room(room_number="PROV-NEW", room_name="New node room",
                    occupancy_status="AVAILABLE", is_active=True)
        db.session.add(room)
        db.session.commit()
        room_id = room.room_id
    created = client.post("/devices", json={"device_id": "NEW-SIM-1",
        "device_code": "NEW-CODE-1", "room_id": room_id,
        "device_kind": "SIMULATED"})
    assert created.status_code == 201
    assert created.json["registration_status"] == "PENDING"
    assert client.patch("/devices/NEW-SIM-1",
                        json={"registration_status": "REGISTERED"}).status_code == 409
    status = client.get("/devices/NEW-SIM-1/provisioning")
    assert status.json["device_kind"] == "SIMULATED"
    assert "ENROLL" in status.json["available_actions"]
    with app.app_context():
        other = Room(room_number="PROV-PHYSICAL", room_name="Future hardware",
                     occupancy_status="AVAILABLE", is_active=True)
        db.session.add(other)
        db.session.commit()
        other_id = other.room_id
    physical = client.post("/devices", json={"device_id": "NEW-PHYS-1",
        "device_code": "NEW-PHYS-CODE", "room_id": other_id,
        "device_kind": "PHYSICAL"})
    assert physical.status_code == 201
    requirements = client.get("/devices/NEW-PHYS-1/provisioning").json
    assert "PHYSICAL_ONBOARDING_DISABLED" in requirements["missing_requirements"]
    assert "ENROLL" not in requirements["available_actions"]
    assert client.post("/devices/NEW-PHYS-1/enrollments",
        json={"device_kind": "PHYSICAL"},
        headers={"Idempotency-Key": "physical-disabled"}).status_code == 409
