"""Versioned administrator scheduling and shared audited request identity."""

import hashlib
import json

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.emergency_broadcast import EmergencyCommand
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.emergency_gateway.config import utc_now
from services.errors import ConflictError, InvalidReferenceError, ServiceError

from .administration import _lock_broadcast, _reason, validate_resume
from .eligibility import require_administrator, validate_locked_devices
from .events import commit_events, lifecycle_hint
from .idempotency import validate_idempotency_key
from .transitions import fence_alert_claim


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def audited_action(action, actor_id, key, reason, params, work):
    """The operation scope check excludes scheduling and reconciliation.
    Use the unique activity source key and store the request/result with its audit.
    """
    try:
        require_administrator(actor_id)
        reason = _reason(reason)
        source = "em1_action:" + _digest([action, actor_id, validate_idempotency_key(key)])
        fingerprint = _digest([reason, params])
        def prior():
            item = db.session.execute(select(ActivityLog).where(
                ActivityLog.source_key == source)).scalar_one_or_none()
            if item and item.details["fingerprint"] != fingerprint:
                raise ConflictError("Idempotency key already used for another request")
            return item.details["result"] if item else None

        result = prior()
        if result is not None:
            db.session.rollback()
            return result
        # Insert before checking versions. The unique index serializes duplicate
        # submissions even when two transactions start before either commits.
        log = add_log(category="AUDIT", event_type="EMERGENCY_" + action,
                      source_key=source, actor_id=str(actor_id))
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            result = prior()
            if result is None:
                raise
            db.session.rollback()
            return result
        result, hint = work(reason)
        log.resource_type = "emergency_broadcast"
        log.resource_id = str(hint["broadcast_id"])
        log.details = {"reason": reason, "fingerprint": fingerprint, "result": result}
        commit_events([hint])
        return result
    except Exception:
        db.session.rollback()
        raise


def schedule(broadcast_id, *, action, expected_version, actor_id, reason, idempotency_key):
    if action not in ("HOLD", "RESUME") or type(expected_version) is not int or expected_version < 1:
        raise InvalidReferenceError("Valid scheduling action and expected_version required")

    def apply(_reason):
        broadcast, targets = _lock_broadcast(broadcast_id)
        if broadcast.version != expected_version:
            raise ConflictError("Broadcast version changed")
        hold = action == "HOLD"
        if broadcast.schedule_state != ("ACTIVE" if hold else "HELD"):
            raise ConflictError("Invalid scheduling transition")
        pending = [t for t in targets if t.reservation_state == "UNRESOLVED"]
        if not pending:
            raise ConflictError("Broadcast has no unresolved targets")
        alerts = [db.session.execute(select(EmergencyCommand).where(
            EmergencyCommand.target_id == t.target_id, EmergencyCommand.kind == "ALERT"
        )).scalar_one() for t in pending]
        now = utc_now()
        if hold:
            for alert in alerts:
                if alert.transmission_state == "LEASED":
                    fence_alert_claim(alert)
                elif alert.transmission_state in ("PERMITTED", "SENT_UNCONFIRMED"):
                    # A permit already handed out remains evidence of possible
                    # exposure. Never reissue its frame after a hold/resume cycle.
                    alert.claim_token_hash = None
                    alert.version += 1
            broadcast.schedule_state = "HELD"
            broadcast.held_at = now
        else:
            validate_resume(pending, lock=True, now=now)
            broadcast.schedule_state = "ACTIVE"
            broadcast.resumed_at = now
        broadcast.version += 1
        result = {"broadcast_id": broadcast_id, "version": broadcast.version,
                  "schedule_state": broadcast.schedule_state}
        return result, lifecycle_hint(broadcast_id, action, [t.target_id for t in pending])

    return audited_action(action, actor_id, idempotency_key, reason,
                          [broadcast_id, expected_version], apply)


def send_eligibility(room_id, *, actor_id):
    """Advisory only. Publication always repeats the checks under locks."""
    require_administrator(actor_id)
    device = db.session.scalar(select(RoomDevice).where(RoomDevice.room_id == room_id))
    result = {"room_id": room_id, "device_id": device.device_id if device else None,
              "live_publication_enabled": False, "eligible": False, "conflict_reasons": []}
    try:
        validate_locked_devices((room_id,), [device] if device else [],
                                current_app.config.get("EM1_RADIO_KEY_PROVIDER"), lock=False)
    except ServiceError as error:
        result["conflict_reasons"].append(str(error))
    else:
        result["eligible"] = True
    return result
