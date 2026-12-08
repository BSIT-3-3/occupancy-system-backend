from datetime import UTC, datetime, timedelta

from flask_jwt_extended import create_access_token
from werkzeug.security import generate_password_hash

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.assistance_request import AssistanceRequest
from database.models.role import Role
from database.models.user import User
from database.models.user_session import UserSession


def _create_request(unauthenticated_client, occupancy_data):
    response = unauthenticated_client.post(
        "/assistance-requests",
        json={
            "room_id": occupancy_data["room_id"],
            "device_id": occupancy_data["device_id"],
            "remarks": "Device-reported assistance event",
        },
        headers={"X-Gateway-Key": occupancy_data["device_key"]},
    )
    assert response.status_code == 201
    return response.json


def _staff_token(app):
    with app.app_context():
        role = Role(role_name="STAFF", description="Regular user")
        db.session.add(role)
        db.session.flush()
        user = User(
            username="assistance-staff",
            password=generate_password_hash("staff-password-123"),
            role_id=role.role_id,
            status="ACTIVE",
        )
        db.session.add(user)
        db.session.flush()
        session = UserSession(
            user_id=user.user_id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        db.session.add(session)
        db.session.flush()
        token = create_access_token(
            identity=str(user.user_id), additional_claims={"sid": session.session_id}
        )
        db.session.commit()
        return token


def test_edit_only_changes_admin_notes_and_preserves_device_event_and_lifecycle(
    app, client, unauthenticated_client, occupancy_data
):
    created = _create_request(unauthenticated_client, occupancy_data)
    request_id = created["assistance_request_id"]
    path = f"/assistance-requests/{request_id}"

    edited = client.put(path, json={"admin_notes": "Caretaker notified"})
    assert edited.status_code == 200
    assert edited.json["admin_notes"] == "Caretaker notified"
    for key in ("assistance_request_id", "room_id", "device_id", "status", "requested_at", "remarks"):
        assert edited.json[key] == created[key]
    assert edited.json["acknowledged_at"] is None
    assert edited.json["resolved_at"] is None

    assert client.put(path, json={"device_id": "OTHER"}).status_code == 400
    assert client.put(path, json={"requested_at": "2020-01-01"}).status_code == 400
    assert client.put(path, json={"remarks": "Changed device event"}).status_code == 400
    assert client.put(path, json={"admin_notes": "x" * 2001}).status_code == 400
    assert client.put(path, json={"status": "RESOLVED"}).status_code == 400
    assert client.put(path, json={"status": "ACKNOWLEDGED"}).status_code == 200
    assert client.put(path, json={"status": "RESOLVED"}).status_code == 200
    assert client.put(path, json={"admin_notes": "Completed"}).status_code == 200

    with app.app_context():
        item = db.session.get(AssistanceRequest, request_id)
        assert item.remarks == "Device-reported assistance event"
        assert item.admin_notes == "Completed"
        assert item.status == "RESOLVED"
        audits = db.session.query(ActivityLog).filter_by(
            category="AUDIT", resource_type="assistance_request", resource_id=str(request_id)
        ).all()
        assert any(log.event_type == "UPDATE_ASSISTANCE_REQUEST" for log in audits)


def test_delete_requires_admin_and_keeps_history(
    app, client, unauthenticated_client, occupancy_data
):
    created = _create_request(unauthenticated_client, occupancy_data)
    request_id = created["assistance_request_id"]
    path = f"/assistance-requests/{request_id}"
    staff_headers = {"Authorization": f"Bearer {_staff_token(app)}"}

    assert unauthenticated_client.put(path, json={"admin_notes": "No"}).status_code == 401
    assert unauthenticated_client.delete(path).status_code == 401
    assert unauthenticated_client.put(path, json={"admin_notes": "No"}, headers=staff_headers).status_code == 403
    assert unauthenticated_client.delete(path, headers=staff_headers).status_code == 403
    assert client.get(path).status_code == 200
    assert client.get("/api/dashboard/summary").json["assistance_counts"]["active_count"] == 1

    deleted = client.delete(path)
    assert deleted.status_code == 200
    assert deleted.json["assistance_request_id"] == request_id
    assert client.get(path).status_code == 404
    assert all(row["assistance_request_id"] != request_id for row in client.get("/assistance-requests").json)
    assert client.put(path, json={"admin_notes": "No"}).status_code == 404
    assert client.delete(path).status_code == 404
    assert client.get("/api/dashboard/summary").json["assistance_counts"]["active_count"] == 0

    with app.app_context():
        item = db.session.get(AssistanceRequest, request_id)
        assert item is not None
        assert item.deleted_at is not None
        event = db.session.query(ActivityLog).filter_by(
            category="EVENT", resource_type="assistance_request", resource_id=str(request_id)
        ).one()
        audit = db.session.query(ActivityLog).filter_by(
            category="AUDIT", resource_type="assistance_request", resource_id=str(request_id),
            event_type="DELETE_ASSISTANCE_REQUEST",
        ).one()
        assert event.event_type == "ASSISTANCE_REQUESTED"
        assert audit.actor_id == str(app.config["TEST_ADMIN_ID"])
