"""Failure-safe publisher for administrator-only Socket.IO events."""

import json
import logging
from datetime import UTC, datetime
from uuid import uuid4

from database.extensions import socketio
from realtime.connections import authorize_connection
from realtime.event_names import PUBLISHED_ADMIN_EVENTS, SCHEMA_VERSION
from realtime import ADMIN_ROOM, SOCKET_NAMESPACE

_logger = logging.getLogger(__name__)


def publish_admin_event(event_name, data):
    """Submit a versioned event to currently authorized administrator sockets.

    Call this only after the related database transaction has committed. All
    failures are logged and converted to ``False`` so they cannot undo a write.
    Returns True only when every authorized recipient accepted the emit call.
    """
    event_id = str(uuid4())
    try:
        return _publish_admin_event(event_name, data, event_id)
    except Exception as error:
        _log_failure(
            event_name if isinstance(event_name, str) else "unknown",
            event_id,
            error,
        )
        return False


def _publish_admin_event(event_name, data, event_id):
    if (
        not isinstance(event_name, str)
        or event_name not in PUBLISHED_ADMIN_EVENTS
        or not isinstance(data, dict)
    ):
        _logger.warning(
            "Socket.IO event publish skipped: event=%s event_id=%s reason=invalid_input",
            event_name if isinstance(event_name, str) else "unknown",
            event_id,
        )
        return False

    try:
        # Validate serialization before inspecting recipients, without logging
        # event data that could contain private or credential-like values.
        json.dumps(data, allow_nan=False)
        envelope = {
            "event_id": event_id,
            "schema_version": SCHEMA_VERSION,
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "data": data,
        }
        recipients = [
            sid
            for sid, _eio_sid in socketio.server.manager.get_participants(
                SOCKET_NAMESPACE, ADMIN_ROOM
            )
        ]
    except Exception as error:
        _log_failure(event_name, event_id, error)
        return False

    authorized_recipients = [sid for sid in recipients if authorize_connection(sid)]
    _logger.info(
        "Socket.IO publish attempt: event=%s event_id=%s authorized_recipients=%d",
        event_name,
        event_id,
        len(authorized_recipients),
    )
    if not authorized_recipients:
        _logger.debug(
            "Socket.IO event has no connected administrators: event=%s event_id=%s",
            event_name,
            event_id,
        )
        return False

    delivered_all = True
    emitted = 0
    for sid in authorized_recipients:
        try:
            socketio.emit(
                event_name,
                envelope,
                to=sid,
                namespace=SOCKET_NAMESPACE,
            )
            emitted += 1
        except Exception as error:
            _log_failure(event_name, event_id, error)
            delivered_all = False
    _logger.info(
        "Socket.IO publish completed: event=%s event_id=%s emitted=%d",
        event_name,
        event_id,
        emitted,
    )
    return delivered_all


def _log_failure(event_name, event_id, error):
    _logger.warning(
        "Socket.IO event publish failed: event=%s event_id=%s error=%s",
        event_name,
        event_id,
        type(error).__name__,
    )
