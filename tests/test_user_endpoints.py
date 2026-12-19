from werkzeug.security import check_password_hash

from database.extensions import db
from database.models.profile import UserProfile
from database.models.role import Role
from database.models.user import User


def test_create_and_read_user_never_exposes_password_hash(client, app):
    with app.app_context():
        role = db.session.query(Role).filter_by(role_name="ADMIN").one()
        role_id = role.role_id

    response = client.post(
        "/users",
        json={
            "username": "alice",
            "password": "correct horse battery staple",
            "role_id": role_id,
        },
    )

    assert response.status_code == 201
    user_id = response.json["user_id"]
    assert response.json == {
        "user_id": user_id,
        "username": "alice",
        "full_name": None,
        "role_id": role_id,
        "status": "ACTIVE",
    }
    assert "password" not in response.json

    with app.app_context():
        user = db.session.get(User, user_id)
        assert check_password_hash(user.password, "correct horse battery staple")
        password_hash = user.password

    for path in ("/users", f"/users/{user_id}"):
        result = client.get(path)
        assert result.status_code == 200
        assert "password" not in result.get_data(as_text=True)
        assert password_hash not in result.get_data(as_text=True)


def test_user_endpoints_validate_json_and_fields(client):
    assert client.post("/users", data="not-json").status_code == 400
    assert client.post("/users", json=[]).status_code == 400
    assert (
        client.post(
            "/users", json={"username": "alice", "password": "secret", "role_id": True}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/users",
            json={
                "username": "a" * 51,
                "password": "secret",
                "role_id": 1,
            },
        ).status_code
        == 400
    )


def test_update_and_delete_user_preserve_existing_endpoint_contract(client, app):
    with app.app_context():
        role = db.session.query(Role).filter_by(role_name="ADMIN").one()
        role_id = role.role_id

    created = client.post(
        "/users",
        json={"username": "before", "password": "initial-password", "role_id": role_id},
    )
    assert created.status_code == 201
    user_id = created.json["user_id"]

    updated = client.put(
        f"/users/{user_id}",
        json={"username": "after", "password": "", "role_id": role_id},
    )
    assert updated.status_code == 200
    assert updated.json["username"] == "after"
    assert "password" not in updated.json
    assert client.put(f"/users/{user_id}", json=[]).status_code == 400

    deleted = client.delete(f"/users/{user_id}")
    assert deleted.status_code == 200
    assert deleted.json == {"message": "User archived"}
    assert all(user["user_id"] != user_id for user in client.get("/users").json)
    assert client.get(f"/users/{user_id}").json["status"] == "ARCHIVED"
    assert client.delete(f"/users/{user_id}").status_code == 409
    assert client.put(f"/users/{user_id}", json={
        "username": "after", "role_id": role_id}).status_code == 409


def test_delete_archives_profile_and_audit_and_revokes_access(
    client, unauthenticated_client, app
):
    from database.models.activity_log import ActivityLog
    from database.models.refresh_token import RefreshToken
    from database.models.user_session import UserSession

    registration = unauthenticated_client.post("/api/auth/register", json={
        "username": "archive-candidate", "password": "registration-password",
        "confirm_password": "registration-password", "first_name": "Archive",
        "last_name": "Candidate"})
    assert registration.status_code == 201
    user_id = registration.json["user"]["user_id"]
    assert client.post(f"/users/{user_id}/approve").status_code == 200
    login = unauthenticated_client.post("/api/auth/login", json={
        "username": "archive-candidate", "password": "registration-password"})
    assert login.status_code == 200
    token = login.json["access_token"]
    assert unauthenticated_client.get("/users", headers={
        "Authorization": f"Bearer {token}"}).status_code == 200
    assert unauthenticated_client.delete(f"/users/{user_id}").status_code == 401
    assert unauthenticated_client.delete(f"/users/{user_id}", headers={
        "Authorization": f"Bearer {token}"}).status_code == 409

    deleted = client.delete(f"/users/{user_id}")
    assert deleted.status_code == 200
    assert all(user["user_id"] != user_id for user in client.get("/users").json)
    assert client.post(f"/users/{user_id}/activate").status_code == 409
    assert unauthenticated_client.get("/users", headers={
        "Authorization": f"Bearer {token}"}).status_code in (401, 403)
    assert unauthenticated_client.post("/api/auth/login", json={
        "username": "archive-candidate", "password": "registration-password"}).status_code == 403
    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.status == "ARCHIVED"
        assert db.session.get(UserProfile, user_id) is not None
        assert all(session.revoked_at is not None for session in
                   db.session.query(UserSession).filter_by(user_id=user_id))
        session_ids = [session.session_id for session in
                       db.session.query(UserSession).filter_by(user_id=user_id)]
        assert all(token.revoked_at is not None for token in
                   db.session.query(RefreshToken).filter(
                       RefreshToken.session_id.in_(session_ids)))
        audit = db.session.query(ActivityLog).filter_by(
            event_type="USER_ARCHIVED", resource_id=str(user_id)).one()
        assert audit.actor_id == str(app.config["TEST_ADMIN_ID"])


def test_user_database_failure_rolls_back_and_hides_exception(
    client, app, monkeypatch, caplog
):
    with app.app_context():
        role = db.session.query(Role).filter_by(role_name="ADMIN").one()
        role_id = role.role_id

    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import Session

    def fail_commit(_session):
        raise SQLAlchemyError("sensitive database statement details")

    monkeypatch.setattr(Session, "commit", fail_commit)
    response = client.post(
        "/users",
        json={
            "username": "alice",
            "password": "long-enough-secret",
            "role_id": role_id,
        },
    )

    assert response.status_code == 500
    assert response.json == {"error": "Database operation failed"}
    assert "sensitive database statement details" not in response.get_data(as_text=True)
    assert "sensitive database statement details" not in caplog.text

    monkeypatch.undo()
    assert [user["username"] for user in client.get("/users").json] == ["test-admin"]


def test_public_registration_creates_user_without_login_access(
    unauthenticated_client, client, app
):
    password = "secure-password-123"
    response = unauthenticated_client.post(
        "/api/auth/register",
        json={
            "username": "self-registered",
            "password": password,
            "confirm_password": password,
            "first_name": "Self",
            "middle_name": "Test",
            "last_name": "Registered",
            "contact_number": "555-0100",
        },
    )
    assert response.status_code == 201
    assert response.json["message"] == "Registration submitted for administrator approval"
    assert response.json["user"]["username"] == "self-registered"
    assert "password" not in response.get_data(as_text=True)
    assert password not in response.get_data(as_text=True)

    with app.app_context():
        user = db.session.query(User).filter_by(username="self-registered").one()
        assert user.role.role_name == "USER"
        assert user.status == "PENDING_APPROVAL"
        assert check_password_hash(user.password, password)
        profile = db.session.get(UserProfile, user.user_id)
        assert profile.first_name == "Self"
        assert profile.middle_name == "Test"
        assert profile.last_name == "Registered"
        assert profile.contact_number == "555-0100"

    login = unauthenticated_client.post(
        "/api/auth/login",
        json={"username": "self-registered", "password": password},
    )
    assert login.status_code == 403
    assert login.json == {"error": "Account is awaiting administrator approval"}

    with app.app_context():
        user_id = db.session.query(User).filter_by(username="self-registered").one().user_id
    approved = client.post(f"/users/{user_id}/approve")
    assert approved.status_code == 200
    assert approved.json["status"] == "ACTIVE"
    assert unauthenticated_client.post("/api/auth/login", json={
        "username": "self-registered", "password": password}).status_code == 200


def test_public_registration_validates_fields_and_duplicate_username(
    unauthenticated_client,
):
    invalid = unauthenticated_client.post(
        "/api/auth/register",
        json={"username": "new-user", "password": "short"},
    )
    assert invalid.status_code == 400

    payload = {
        "username": "duplicate-user",
        "password": "registration-password",
        "confirm_password": "registration-password",
        "first_name": "Duplicate",
        "last_name": "User",
    }
    assert (
        unauthenticated_client.post("/api/auth/register", json=payload).status_code
        == 201
    )
    duplicate = unauthenticated_client.post("/api/auth/register", json=payload)
    assert duplicate.status_code == 409
    assert duplicate.json == {"error": "Username already exists"}

    mismatch = unauthenticated_client.post("/api/auth/register", json={
        **payload, "username": "mismatched-user", "confirm_password": "different-password"})
    assert mismatch.status_code == 400
    assert mismatch.json == {"error": "Passwords do not match"}

    self_admin = unauthenticated_client.post("/api/auth/register", json={
        **payload, "username": "self-admin", "role_id": 1})
    assert self_admin.status_code == 400
    assert self_admin.json == {"error": "Unsupported registration fields"}


def test_account_approval_rejection_and_access_revocation(client, unauthenticated_client, app):
    from database.models.activity_log import ActivityLog

    def register(username):
        response = unauthenticated_client.post("/api/auth/register", json={
            "username": username, "password": "registration-password",
            "confirm_password": "registration-password", "first_name": "Test",
            "last_name": "Account"})
        assert response.status_code == 201
        return response.json["user"]["user_id"]

    approved_id = register("approved-account")
    assert unauthenticated_client.post(
        f"/users/{approved_id}/approve").status_code == 401
    assert client.post(f"/users/{approved_id}/activate").status_code == 409
    approved = client.post(f"/users/{approved_id}/approve")
    assert approved.status_code == 200
    assert approved.json["status"] == "ACTIVE"
    assert client.post(f"/users/{approved_id}/approve").status_code == 409
    login = unauthenticated_client.post("/api/auth/login", json={
        "username": "approved-account", "password": "registration-password"})
    assert login.status_code == 200
    access_token = login.json["access_token"]
    assert unauthenticated_client.get("/users", headers={
        "Authorization": f"Bearer {access_token}"}).status_code == 200

    deactivated = client.post(f"/users/{approved_id}/deactivate")
    assert deactivated.status_code == 200
    assert deactivated.json["status"] == "INACTIVE"
    assert unauthenticated_client.get("/users", headers={
        "Authorization": f"Bearer {access_token}"}).status_code in (401, 403)
    assert unauthenticated_client.post("/api/auth/login", json={
        "username": "approved-account", "password": "registration-password"}).status_code == 403
    assert client.post(f"/users/{approved_id}/activate").status_code == 200

    with app.app_context():
        events = {entry.event_type for entry in db.session.query(ActivityLog).filter(
            ActivityLog.resource_id == str(approved_id)).all()}
        assert {"USER_APPROVED", "USER_DEACTIVATED", "USER_ACTIVATED"} <= events


def test_pending_registration_can_be_rejected(client, unauthenticated_client):
    registered = unauthenticated_client.post("/api/auth/register", json={
        "username": "rejected-account", "password": "registration-password",
        "confirm_password": "registration-password", "first_name": "Test",
        "last_name": "Account"})
    rejected_id = registered.json["user"]["user_id"]
    assert client.post(f"/users/{rejected_id}/reject").json["status"] == "REJECTED"
    assert client.post(f"/users/{rejected_id}/approve").status_code == 409
    assert unauthenticated_client.post("/api/auth/login", json={
        "username": "rejected-account", "password": "registration-password"}).status_code == 403


def test_last_admin_guard_and_generic_update_cannot_approve(client, unauthenticated_client, app):
    with app.app_context():
        admin = db.session.query(User).filter_by(username="test-admin").one()
        role_id = admin.role_id
        admin_id = admin.user_id
    assert client.post(f"/users/{admin_id}/deactivate").status_code == 409
    assert client.delete(f"/users/{admin_id}").status_code == 409

    registered = unauthenticated_client.post("/api/auth/register", json={
        "username": "pending-account", "password": "registration-password",
        "confirm_password": "registration-password", "first_name": "Pending",
        "last_name": "Account"})
    user_id = registered.json["user"]["user_id"]
    bypass = client.put(f"/users/{user_id}", json={
        "username": "pending-account", "role_id": role_id, "status": "ACTIVE"})
    assert bypass.status_code == 409
    with app.app_context():
        assert db.session.get(User, user_id).status == "PENDING_APPROVAL"
    assert client.post(f"/users/{user_id}/approve").status_code == 200
