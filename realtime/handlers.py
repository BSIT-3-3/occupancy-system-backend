"""Socket.IO connection authentication and room membership handlers."""

from flask import current_app, request
from flask_socketio import join_room
from flask_jwt_extended.utils import decode_token

from api.security import validate_admin_access_token
from database.extensions import db, socketio
from realtime.connections import register_connection, unregister_connection
from realtime import ADMIN_ROOM, SOCKET_NAMESPACE


@socketio.on("connect", namespace=SOCKET_NAMESPACE)
def authenticate_connection(auth):
    token = auth.get("access_token") if isinstance(auth, dict) else None
    if not isinstance(token, str) or not token:
        return False

    try:
        # A Socket.IO context can outlive an HTTP request; discard cached ORM
        # state so account and session revocations are checked against DB state.
        db.session.expire_all()
        user, _status = validate_admin_access_token(token)
        if user is None:
            return False
        claims = decode_token(token)
        session_id = int(claims["sid"])
    except Exception:
        current_app.logger.warning("Socket.IO administrator authentication failed")
        return False

    join_room(ADMIN_ROOM, namespace=SOCKET_NAMESPACE)
    register_connection(
        request.sid,
        token,
        user.user_id,
        session_id,
        current_app._get_current_object(),
    )


@socketio.on("disconnect", namespace=SOCKET_NAMESPACE)
def cleanup_connection(_reason=None):
    unregister_connection(request.sid)
