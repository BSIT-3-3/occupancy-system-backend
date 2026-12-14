from datetime import UTC, datetime, timedelta

from flask_jwt_extended import create_access_token
from werkzeug.security import generate_password_hash

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.assistance_request import AssistanceRequest
from database.models.notification import Notification
from database.models.notification_read import NotificationRead
from database.models.role import Role
from database.models.room_device import RoomDevice
from database.models.user import User
from database.models.user_session import UserSession
from services.device.monitoring import reconcile_offline_devices


def test_notification_polling_auth_validation_and_paging(
    app, client, unauthenticated_client, occupancy_data
):
    url = "/api/notifications"
    assert unauthenticated_client.get(url).status_code == 401
    assert client.get(f"{url}?limit=0").status_code == 400
    assert client.get(f"{url}?after_id=-1").status_code == 400
    assert client.get(f"{url}?limit=abc").status_code == 400
    assert client.get(url).json == {
        "items": [], "next_cursor": None, "unread_count": 0
    }

    headers = {"X-Device-Key": occupancy_data["device_key"]}
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
    }
    for _ in range(3):
        assert (
            unauthenticated_client.post(
                "/assistance-requests", json=payload, headers=headers
            ).status_code
            == 201
        )

    recent = client.get(f"{url}?limit=2").json
    assert len(recent["items"]) == 2
    assert recent["items"][0]["notification_id"] > recent["items"][1]["notification_id"]
    first_id = recent["items"][1]["notification_id"] - 1
    page_one = client.get(f"{url}?after_id={first_id}&limit=1").json
    page_two = client.get(f"{url}?after_id={page_one['next_cursor']}&limit=1").json
    assert (
        page_one["items"][0]["notification_id"] + 1
        == page_two["items"][0]["notification_id"]
    )
    assert page_one["items"][0]["notification_type"] == "ASSISTANCE_REQUESTED"
    assert recent["unread_count"] == 3
    assert all(item["is_read"] is False for item in recent["items"])


def test_read_status_is_persisted_per_administrator(
    app, client, unauthenticated_client, occupancy_data
):
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
    }
    for _ in range(2):
        assert unauthenticated_client.post(
            "/assistance-requests", json=payload, headers=headers
        ).status_code == 201

    first = client.get("/api/notifications").json
    assert first["unread_count"] == 2
    notification_id = first["items"][0]["notification_id"]
    read_url = f"/api/notifications/{notification_id}/read"
    assert unauthenticated_client.post(read_url).status_code == 401
    assert client.post("/api/notifications/999999/read").status_code == 404
    assert client.post(read_url).json == {
        "notification_id": notification_id,
        "is_read": True,
        "unread_count": 1,
    }
    assert client.post(read_url).json["unread_count"] == 1
    refreshed = client.get("/api/notifications").json
    assert refreshed["unread_count"] == 1
    assert refreshed["items"][0]["is_read"] is True

    with app.app_context():
        assert db.session.query(NotificationRead).filter_by(
            user_id=app.config["TEST_ADMIN_ID"],
            notification_id=notification_id,
        ).count() == 1
        admin_role = db.session.query(Role).filter_by(role_name="ADMIN").one()
        second_admin = User(
            username="second-admin",
            password=generate_password_hash("second-admin-password-123"),
            role_id=admin_role.role_id,
            status="ACTIVE",
        )
        db.session.add(second_admin)
        db.session.flush()
        session = UserSession(
            user_id=second_admin.user_id,
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
        db.session.add(session)
        db.session.flush()
        token = create_access_token(
            identity=str(second_admin.user_id),
            additional_claims={"sid": session.session_id},
        )
        db.session.commit()

    second_client = app.test_client()
    second_client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    second_view = second_client.get("/api/notifications").json
    assert second_view["unread_count"] == 2
    assert all(item["is_read"] is False for item in second_view["items"])


def test_get_and_delete_notification(app, client, unauthenticated_client, occupancy_data):
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
    }
    assert unauthenticated_client.post(
        "/assistance-requests", json=payload, headers=headers
    ).status_code == 201
    notification_id = client.get("/api/notifications").json["items"][0]["notification_id"]
    url = f"/api/notifications/{notification_id}"

    assert unauthenticated_client.get(url).status_code == 401
    assert unauthenticated_client.delete(url).status_code == 401
    assert client.get("/api/notifications/999999").status_code == 404
    assert client.delete("/api/notifications/999999").status_code == 404
    assert client.get(url).json["is_read"] is False
    assert client.post(f"{url}/read").status_code == 200
    assert client.get(url).json["is_read"] is True
    assert client.delete(url).json == {"message": "Notification deleted"}
    assert client.get(url).status_code == 404
    assert client.get("/api/notifications").json["unread_count"] == 0
    with app.app_context():
        assert db.session.get(Notification, notification_id) is None
        assert db.session.query(NotificationRead).filter_by(
            notification_id=notification_id
        ).count() == 0


def test_clear_all_notifications_preserves_sources_and_accepts_new_events(
    app, client, unauthenticated_client, occupancy_data
):
    url = "/api/notifications"
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
    }
    for _ in range(2):
        assert unauthenticated_client.post(
            "/assistance-requests", json=payload, headers=headers
        ).status_code == 201
    notifications = client.get(url).json["items"]
    assert len(notifications) == 2
    assert client.post(f"{url}/{notifications[0]['notification_id']}/read").status_code == 200

    assert unauthenticated_client.delete(url).status_code == 401
    with app.app_context():
        staff_role = db.session.query(Role).filter_by(role_name="STAFF").one_or_none()
        if staff_role is None:
            staff_role = Role(role_name="STAFF")
            db.session.add(staff_role)
            db.session.flush()
        staff = User(
            username="notification-staff",
            password=generate_password_hash("staff-password-123"),
            role_id=staff_role.role_id,
            status="ACTIVE",
        )
        db.session.add(staff)
        db.session.flush()
        session = UserSession(
            user_id=staff.user_id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        db.session.add(session)
        db.session.flush()
        staff_token = create_access_token(
            identity=str(staff.user_id),
            additional_claims={"sid": session.session_id},
        )
        db.session.commit()
    assert unauthenticated_client.delete(
        url, headers={"Authorization": f"Bearer {staff_token}"}
    ).status_code == 403

    cleared = client.delete(url)
    assert cleared.status_code == 200
    assert cleared.json == {
        "cleared_count": 2,
        "cleared_through_id": notifications[0]["notification_id"],
    }
    assert client.get(url).json["items"] == []
    assert client.get(url).json["unread_count"] == 0
    assert client.delete(url).json["cleared_count"] == 0
    with app.app_context():
        assert db.session.query(AssistanceRequest).count() == 2
        assert db.session.query(NotificationRead).count() == 0
        assert db.session.query(ActivityLog).filter_by(
            category="AUDIT", event_type="NOTIFICATIONS_CLEARED"
        ).count() == 2

    assert unauthenticated_client.post(
        "/assistance-requests", json=payload, headers=headers
    ).status_code == 201
    assert len(client.get(url).json["items"]) == 1


def test_gateway_occupancy_and_heartbeat_notifications_are_not_duplicated(
    app, client, unauthenticated_client, occupancy_data
):
    now = datetime.now(UTC)
    payload = {
        "gateway_id": "GW-1",
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
        "timestamp": now.isoformat(),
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
    assert (
        unauthenticated_client.post(
            f"/api/gateway/devices/{occupancy_data['device_id']}/heartbeat",
            headers=headers,
        ).status_code
        == 200
    )
    assert [
        item["notification_type"]
        for item in client.get("/api/notifications").json["items"]
    ] == ["OCCUPANCY_CHANGED", "DEVICE_ONLINE"]

    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.last_communication_at = now - timedelta(minutes=10)
        db.session.commit()
        assert reconcile_offline_devices(120, now=now) == 1
        assert reconcile_offline_devices(120, now=now) == 0
        assert (
            db.session.query(Notification)
            .filter_by(notification_type="DEVICE_OFFLINE")
            .count()
            == 1
        )


def test_direct_occupancy_notifies_only_on_status_change(
    client, unauthenticated_client, occupancy_data
):
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
    }
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    for _ in range(2):
        assert (
            unauthenticated_client.post(
                "/api/occupancy/events", json=payload, headers=headers
            ).status_code
            == 201
        )
    items = client.get("/api/notifications").json["items"]
    assert [item["notification_type"] for item in items] == ["OCCUPANCY_CHANGED"]
