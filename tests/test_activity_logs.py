from datetime import UTC, datetime

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.role import Role
from services.security.device_keys import provision_device_key


def test_log_routes_require_admin_and_validate_filters(client, unauthenticated_client):
    for category in ("events", "system", "communication", "audit"):
        assert unauthenticated_client.get(f"/api/logs/{category}").status_code == 401
        assert client.get(f"/api/logs/{category}").json == {
            "items": [],
            "next_cursor": None,
        }
    assert client.get("/api/logs/other").status_code == 404
    assert client.get("/api/logs/events?limit=0").status_code == 400
    assert client.get("/api/logs/events?before_id=bad").status_code == 400
    assert client.get("/api/logs/events?room_id=-1").status_code == 400
    assert client.get("/api/logs/events/999").status_code == 404


def test_event_logs_page_filter_and_avoid_gateway_retry_duplicates(
    app, client, unauthenticated_client, occupancy_data
):
    payload = {
        "gateway_id": "GW-1",
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
        "timestamp": datetime.now(UTC).isoformat(),
    }
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    assert (
        unauthenticated_client.post(
            "/api/gateway/messages", json=payload, headers=headers
        ).status_code
        == 201
    )
    assert (
        unauthenticated_client.post(
            "/api/gateway/messages", json=payload, headers=headers
        ).status_code
        == 200
    )

    events = client.get("/api/logs/events?limit=1").json
    assert len(events["items"]) == 1
    older = client.get(f"/api/logs/events?before_id={events['next_cursor']}").json
    assert len(older["items"]) == 1
    assert {item["event_type"] for item in events["items"] + older["items"]} == {
        "OCCUPANCY_RECORDED",
        "DEVICE_ONLINE",
    }
    event_id = events["items"][0]["log_id"]
    assert client.get(f"/api/logs/events/{event_id}").json["log_id"] == event_id
    assert client.get(f"/api/logs/audit/{event_id}").status_code == 404
    assert (
        len(
            client.get(
                f"/api/logs/events?room_id={occupancy_data['room_id']}&event_type=OCCUPANCY_RECORDED"
            ).json["items"]
        )
        == 1
    )

    communication = client.get("/api/logs/communication").json["items"]
    assert [item["event_type"] for item in communication] == [
        "GATEWAY_OCCUPANCY_ACCEPTED"
    ]
    assert (
        unauthenticated_client.post(
            "/api/gateway/messages",
            json=payload,
            headers={"X-Device-Key": "invalid"},
        ).status_code
        == 401
    )
    assert client.get("/api/logs/communication").json["items"][0]["event_type"] == (
        "GATEWAY_REQUEST_REJECTED"
    )
    with app.app_context():
        assert (
            db.session.query(ActivityLog)
            .filter_by(event_type="GATEWAY_OCCUPANCY_ACCEPTED")
            .count()
            == 1
        )


def test_authentication_and_account_changes_are_audited_without_secrets(
    app, client, unauthenticated_client
):
    assert (
        unauthenticated_client.post(
            "/api/auth/login",
            json={"username": "test-admin", "password": "wrong-password"},
        ).status_code
        == 401
    )
    login = unauthenticated_client.post(
        "/api/auth/login",
        json={"username": "test-admin", "password": "test-admin-password-123"},
    )
    assert login.status_code == 200
    with app.app_context():
        role_id = db.session.query(Role).filter_by(role_name="ADMIN").one().role_id
    created = client.post(
        "/users",
        json={
            "username": "new-admin",
            "password": "new-password-123",
            "role_id": role_id,
        },
    )
    assert created.status_code == 201
    logs = client.get("/api/logs/audit").json["items"]
    assert {item["event_type"] for item in logs} == {
        "AUTH_LOGIN_REJECTED",
        "AUTH_LOGIN_SUCCEEDED",
        "CREATE_USER",
    }
    created_log = next(item for item in logs if item["event_type"] == "CREATE_USER")
    assert created_log["actor_id"] == str(app.config["TEST_ADMIN_ID"])
    assert created_log["resource_id"] == str(created.json["user_id"])
    assert "new-password-123" not in str(logs)
    assert login.json["access_token"] not in str(logs)


def test_emergency_delivery_changes_and_system_errors_are_logged(
    app, client, unauthenticated_client, occupancy_data
):
    @app.get("/test-system-error")
    def test_system_error():
        return {"error": "example"}, 500

    sent = client.post(
        "/api/emergencies",
        json={
            "message_text": "Evacuate",
            "target_room_ids": [occupancy_data["room_id"]],
            "confirmed": True,
        },
    )
    assert sent.status_code == 201
    broadcast_id = sent.json["broadcast_id"]
    url = (
        f"/api/gateway/devices/{occupancy_data['device_id']}"
        f"/emergency-broadcasts/{broadcast_id}/dispatch"
    )
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    for _ in range(2):
        assert unauthenticated_client.post(url, headers=headers).status_code == 200
    assert [
        item["event_type"]
        for item in client.get("/api/logs/communication").json["items"]
    ] == ["BROADCAST_DISPATCHED"]
    assert client.get("/api/logs/events?event_type=EMERGENCY_BROADCAST_CREATED").json[
        "items"
    ][0]["resource_id"] == str(broadcast_id)
    assert client.get("/api/logs/audit?event_type=CREATE_EMERGENCY_BROADCAST").json[
        "items"
    ][0]["resource_id"] == str(broadcast_id)

    assert unauthenticated_client.get("/test-system-error").status_code == 500
    assert client.get("/api/logs/system").json["items"][0]["event_type"] == (
        "REQUEST_FAILED"
    )


def test_cli_account_and_device_key_actions_log_without_credentials(
    app, client, occupancy_data
):
    runner = app.test_cli_runner()
    created = runner.invoke(
        args=[
            "create-admin",
            "--username",
            "cli-admin",
            "--password",
            "cli-password-123",
        ]
    )
    assert created.exit_code == 0
    with app.app_context():
        credential = provision_device_key(occupancy_data["device_id"])
    logs = client.get("/api/logs/audit").json["items"]
    assert {item["event_type"] for item in logs} == {
        "ADMIN_BOOTSTRAPPED",
        "DEVICE_KEY_ROTATED",
    }
    assert credential not in str(logs)
    assert "cli-password-123" not in str(logs)
