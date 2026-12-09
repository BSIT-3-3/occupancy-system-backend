"""Process-local registry and lifecycle checks for Socket.IO connections."""

from threading import Condition

from api.security import validate_admin_access_token
from database.extensions import db, socketio
from realtime import SOCKET_NAMESPACE

_condition = Condition()
_connections = {}
_monitor_running = False


def register_connection(sid, token, user_id, session_id, app):
    global _monitor_running
    with _condition:
        _connections[sid] = {
            "token": token,
            "user_id": user_id,
            "session_id": session_id,
            "app": app,
        }
        if not _monitor_running:
            _monitor_running = True
            socketio.start_background_task(_monitor_connections)


def unregister_connection(sid):
    with _condition:
        _connections.pop(sid, None)
        if not _connections:
            _condition.notify_all()


def is_connection_registered(sid):
    with _condition:
        return sid in _connections


def authorize_connection(sid):
    """Recheck a registered socket against its current JWT/session/account state."""
    with _condition:
        connection = _connections.get(sid)
    if connection is None:
        _disconnect_socket(sid)
        return False

    app = connection["app"]
    status = None
    try:
        with app.app_context():
            db.session.expire_all()
            user, status = validate_admin_access_token(connection["token"])
    except Exception as error:
        app.logger.warning(
            "Socket.IO authorization recheck failed: type=%s",
            type(error).__name__,
        )
        user = None

    if user is None:
        if app.config.get("REALTIME_DIAGNOSTICS"):
            app.logger.info(
                "Socket.IO connection authorization expired or revoked: status=%s",
                status if status is not None else "error",
            )
        _disconnect_socket(sid)
        unregister_connection(sid)
        return False
    return True


def disconnect_session_connections(session_id):
    _disconnect_matching(session_id=session_id)


def disconnect_user_connections(user_id):
    _disconnect_matching(user_id=user_id)


def _disconnect_matching(*, user_id=None, session_id=None):
    with _condition:
        matches = [
            sid for sid, connection in _connections.items()
            if (user_id is None or connection["user_id"] == user_id)
            and (session_id is None or connection["session_id"] == session_id)
        ]
    for sid in matches:
        _disconnect_socket(sid)


def _disconnect_socket(sid):
    try:
        socketio.server.disconnect(sid, namespace=SOCKET_NAMESPACE)
    except Exception:
        # A concurrent disconnect is already cleanup in progress.
        unregister_connection(sid)


def _monitor_connections():
    global _monitor_running
    while True:
        with _condition:
            if not _connections:
                _monitor_running = False
                return
            interval = min(
                connection["app"].config["SOCKETIO_AUTH_CHECK_INTERVAL"]
                for connection in _connections.values()
            )
            _condition.wait(timeout=interval)
            connections = list(_connections.items())

        for sid, connection in connections:
            authorize_connection(sid)
