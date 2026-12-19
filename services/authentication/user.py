from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import generate_password_hash

from database.extensions import db
from database.models.profile import UserProfile
from database.models.refresh_token import RefreshToken
from database.models.role import Role
from database.models.user import User
from database.models.user_session import UserSession
from services.activity_log.logs import add_log
from services.errors import (
    ConflictError,
    InvalidReferenceError,
    NotFoundError,
)

ADMIN_ROLE_NAME = "ADMIN"
PUBLIC_REGISTRATION_ROLE = "USER"
PENDING_APPROVAL = "PENDING_APPROVAL"
ACTIVE = "ACTIVE"
INACTIVE = "INACTIVE"
REJECTED = "REJECTED"
ARCHIVED = "ARCHIVED"


def register_user(data):
    """Create a public USER account and its profile atomically."""
    try:
        if username_taken(data["username"]):
            raise ConflictError("Username already exists")

        role = Role.query.filter_by(role_name=PUBLIC_REGISTRATION_ROLE).first()
        if role is None:
            role = Role(
                role_name=PUBLIC_REGISTRATION_ROLE,
                description="Registered user",
            )
            db.session.add(role)
            db.session.flush()

        full_name = " ".join(
            filter(
                None,
                [data["first_name"], data.get("middle_name"), data["last_name"]],
            )
        )
        user = User(
            username=data["username"],
            password=generate_password_hash(data["password"]),
            full_name=full_name,
            role_id=role.role_id,
            status=PENDING_APPROVAL,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            UserProfile(
                user_id=user.user_id,
                first_name=data["first_name"],
                middle_name=data.get("middle_name"),
                last_name=data["last_name"],
                contact_number=data.get("contact_number"),
            )
        )
        db.session.commit()
        return user
    except SQLAlchemyError:
        db.session.rollback()
        raise


def username_taken(username, exclude_id=None):
    query = db.session.query(User).filter(User.username == username)
    if exclude_id is not None:
        query = query.filter(User.user_id != exclude_id)
    return query.first() is not None


def create_user(data):
    try:
        role = db.session.get(Role, data["role_id"])
        if role is None or role.role_name != ADMIN_ROLE_NAME:
            raise InvalidReferenceError("Only ADMIN accounts are supported")
        if username_taken(data["username"]):
            raise ConflictError("Username already exists")
        status = (data.get("status") or ACTIVE).upper()
        if status not in (ACTIVE, INACTIVE):
            raise ConflictError("Use account approval for pending registrations")

        user = User(
            username=data["username"],
            password=generate_password_hash(data["password"]),
            full_name=data.get("full_name"),
            role_id=data["role_id"],
            status=status,
        )
        db.session.add(user)
        db.session.commit()
        return user
    except SQLAlchemyError:
        db.session.rollback()
        raise


def list_users():
    return db.session.query(User).filter(User.status != ARCHIVED).all()


def get_user(user_id):
    return db.session.get(User, user_id)


def update_user(user, data):
    try:
        _lock_admin_role()
        user = _locked_user(user.user_id)
        if user is None:
            raise NotFoundError("User not found")
        if (user.status or "").upper() == ARCHIVED:
            raise ConflictError("Archived accounts cannot be edited")
        role = db.session.get(Role, data["role_id"])
        if role is None or role.role_name != ADMIN_ROLE_NAME:
            raise InvalidReferenceError("Only ADMIN accounts are supported")
        if username_taken(data["username"], exclude_id=user.user_id):
            raise ConflictError("Username already exists")
        if ((user.status or "").upper() == PENDING_APPROVAL
                and user.role_id != data["role_id"]):
            raise ConflictError("Use Approve to grant administrator access")
        if "status" in data and data["status"].upper() != (user.status or "").upper():
            raise ConflictError("Use Approve, Reject, Activate, or Deactivate to change account status")

        user.username = data["username"]
        if "full_name" in data:
            user.full_name = data["full_name"]
        user.role_id = data["role_id"]
        # Editing account details cannot approve or reactivate an account.
        if data.get("password"):
            user.password = generate_password_hash(data["password"])
        db.session.commit()
        return user
    except SQLAlchemyError:
        db.session.rollback()
        raise


def delete_user(user_id, actor_id):
    """Archive an account and revoke access while retaining historical references."""
    try:
        _lock_admin_role()
        user = _locked_user(user_id)
        if user is None:
            raise NotFoundError("User not found")
        if str(user.user_id) == str(actor_id):
            raise ConflictError("You cannot delete your own account")
        previous_status = (user.status or "").upper()
        if previous_status == ARCHIVED:
            raise ConflictError("Account is already deleted")
        _require_another_active_admin(user)
        user.status = ARCHIVED
        _revoke_user_sessions(user.user_id)
        add_log(category="AUDIT", event_type="USER_ARCHIVED", actor_id=str(actor_id),
                resource_type="user", resource_id=str(user.user_id),
                details={"previous_status": previous_status, "new_status": ARCHIVED})
        db.session.commit()
        return user
    except SQLAlchemyError:
        db.session.rollback()
        raise


def _lock_admin_role():
    role = db.session.query(Role).filter_by(role_name=ADMIN_ROLE_NAME).with_for_update().first()
    if role is None:
        raise InvalidReferenceError("ADMIN role unavailable")
    return role


def _locked_user(user_id):
    return db.session.query(User).filter_by(user_id=user_id).with_for_update().first()


def _require_another_active_admin(user):
    if user.role.role_name != ADMIN_ROLE_NAME or (user.status or "").upper() != ACTIVE:
        return
    remaining = db.session.query(User).filter(
        User.user_id != user.user_id,
        User.role_id == user.role_id,
        db.func.upper(User.status) == ACTIVE,
    ).count()
    if remaining == 0:
        raise ConflictError("The last active administrator cannot be deactivated or deleted")


def _revoke_user_sessions(user_id):
    now = datetime.now(UTC)
    sessions = (db.session.query(UserSession).filter_by(user_id=user_id)
                .order_by(UserSession.session_id).with_for_update().all())
    session_ids = [session.session_id for session in sessions]
    for session in sessions:
        if session.revoked_at is None:
            session.revoked_at = now
            session.revoke_reason = "account_unavailable"
    if session_ids:
        db.session.query(RefreshToken).filter(
            RefreshToken.session_id.in_(session_ids),
            RefreshToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)


def transition_account(user_id, action, actor_id):
    """Apply one administrator-authorized account transition and audit it atomically."""
    transitions = {
        "approve": (PENDING_APPROVAL, ACTIVE, "USER_APPROVED"),
        "reject": (PENDING_APPROVAL, REJECTED, "USER_REJECTED"),
        "activate": (INACTIVE, ACTIVE, "USER_ACTIVATED"),
        "deactivate": (ACTIVE, INACTIVE, "USER_DEACTIVATED"),
    }
    if action not in transitions:
        raise ValueError("Unsupported account action")
    try:
        admin_role = _lock_admin_role()
        user = _locked_user(user_id)
        if user is None:
            raise NotFoundError("User not found")
        old_status, new_status, event_type = transitions[action]
        if (user.status or "").upper() != old_status:
            raise ConflictError("Account state changed; refresh the list and try again")
        if action == "approve":
            user.role_id = admin_role.role_id
        elif action in ("activate", "deactivate") and user.role_id != admin_role.role_id:
            raise ConflictError("Only administrator accounts can be activated or deactivated")
        if action == "deactivate":
            _require_another_active_admin(user)
        user.status = new_status
        if action in ("reject", "deactivate"):
            _revoke_user_sessions(user.user_id)
        add_log(category="AUDIT", event_type=event_type, actor_id=str(actor_id),
                resource_type="user", resource_id=str(user.user_id),
                details={"previous_status": old_status, "new_status": new_status})
        db.session.commit()
        return user
    except SQLAlchemyError:
        db.session.rollback()
        raise
