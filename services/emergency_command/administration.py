"""Administrator EM1 termination orchestration; no publication or transport."""
import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyOperation,
)
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.errors import ConflictError, InvalidReferenceError, NotFoundError

from .commands import ensure_stop_command
from .eligibility import require_administrator
from .idempotency import validate_idempotency_key
from .reservations import release_target_reservation
from .transitions import _as_utc, attempts_for_command, transition_command


def _reason(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise InvalidReferenceError("Reason must contain 1–500 characters")
    return value.strip()


def _existing(scope, actor, key, fingerprint):
    operation = db.session.execute(select(EmergencyOperation).where(
        EmergencyOperation.scope == scope, EmergencyOperation.actor_id == actor,
        EmergencyOperation.idempotency_key == key,
    )).scalar_one_or_none()
    if operation and operation.request_fingerprint != fingerprint:
        raise ConflictError("Idempotency key was used for a different request")
    return operation


def _lock_broadcast(broadcast_id):
    identity = db.session.get(EmergencyBroadcast, broadcast_id)
    if identity is None or identity.protocol_mode != "EM1":
        raise NotFoundError("EM1 broadcast not found")
    device_ids = db.session.execute(select(EmergencyBroadcastTarget.recipient_device_id)
        .where(EmergencyBroadcastTarget.broadcast_id == broadcast_id)).scalars().all()
    db.session.execute(select(RoomDevice).where(RoomDevice.device_id.in_(device_ids))
        .order_by(RoomDevice.device_id).with_for_update()
        .execution_options(populate_existing=True)).scalars().all()
    broadcast = db.session.execute(select(EmergencyBroadcast)
        .where(EmergencyBroadcast.broadcast_id == broadcast_id).with_for_update()
        .execution_options(populate_existing=True)).scalar_one()
    targets = db.session.execute(select(EmergencyBroadcastTarget)
        .where(EmergencyBroadcastTarget.broadcast_id == broadcast_id)
        .order_by(EmergencyBroadcastTarget.target_id).with_for_update()
        .execution_options(populate_existing=True)).scalars().all()
    db.session.execute(select(EmergencyCommand)
        .where(EmergencyCommand.target_id.in_([t.target_id for t in targets]))
        .order_by(EmergencyCommand.command_id).with_for_update()
        .execution_options(populate_existing=True)).scalars().all()
    return broadcast, targets


def project_target(target):
    commands = db.session.execute(select(EmergencyCommand)
        .where(EmergencyCommand.target_id == target.target_id)
        .order_by(EmergencyCommand.command_id)).scalars().all()
    return {
        "target_id": target.target_id, "device_id": target.recipient_device_id,
        "reservation_state": target.reservation_state,
        "intent": target.administrative_intent, "final_outcome": target.final_outcome,
        "termination_evidence": target.termination_evidence,
        "delivery_status": target.delivery_status,
        "acknowledgments": [{
            "method": ack.method, "administrator_id": ack.administrator_id,
            "administrator_at": ack.administrator_at.isoformat() if ack.administrator_at else None,
            "reason": ack.reason, "received_at": ack.received_at.isoformat(),
        } for ack in db.session.execute(select(EmergencyAcknowledgment)
            .where(EmergencyAcknowledgment.target_id == target.target_id)
            .order_by(EmergencyAcknowledgment.acknowledgment_id)).scalars()],
        "status": "FINALIZED" if target.reservation_state == "RELEASED" else "PENDING",
        "commands": [{"command_id": c.command_id, "kind": c.kind,
                      "state": c.transmission_state} for c in commands],
    }


def read_broadcast(broadcast_id, *, actor_id):
    require_administrator(actor_id)
    broadcast = db.session.get(EmergencyBroadcast, broadcast_id)
    if broadcast is None or broadcast.protocol_mode != "EM1":
        raise NotFoundError("EM1 broadcast not found")
    return {"broadcast_id": broadcast_id, "schedule_state": broadcast.schedule_state,
            "targets": [project_target(t) for t in sorted(
                broadcast.targets, key=lambda t: t.target_id)]}


def terminate(broadcast_id, *, target_id=None, intent, actor_id, reason, idempotency_key):
    if intent not in ("RESOLVE", "CANCEL") or (intent == "CANCEL" and target_id is None):
        raise InvalidReferenceError("Unsupported termination operation")
    reason, key = _reason(reason), validate_idempotency_key(idempotency_key)
    scope = "RESOLVE_ALL" if target_id is None else intent + "_TARGET"
    fingerprint = hashlib.sha256(json.dumps(
        [broadcast_id, target_id, intent, reason], separators=(",", ":")
    ).encode()).hexdigest()
    try:
        require_administrator(actor_id)
        _, targets = _lock_broadcast(broadcast_id)
        previous = _existing(scope, actor_id, key, fingerprint)
        if previous:
            result = previous.result_summary
            db.session.rollback()
            return result
        if target_id is not None:
            targets = [t for t in targets if t.target_id == target_id]
            if not targets:
                raise NotFoundError("Target not found in broadcast")
        now, results = datetime.now(UTC), []
        for target in targets:
            if target.reservation_state == "RELEASED":
                results.append(project_target(target))
                continue
            if target.administrative_intent not in (None, intent):
                if target_id is not None:
                    raise ConflictError("Target already has conflicting termination intent")
                results.append({**project_target(target), "status": "CONFLICT"})
                continue
            first_intent = target.administrative_intent is None
            target.administrative_intent = intent
            target.intent_at = target.intent_at or now
            if first_intent:
                target.version += 1
            if intent == "RESOLVE":
                acknowledgment = db.session.execute(select(EmergencyAcknowledgment).where(
                    EmergencyAcknowledgment.target_id == target.target_id,
                    EmergencyAcknowledgment.method == "ADMIN",
                )).scalar_one_or_none()
                if acknowledgment is None:
                    db.session.add(EmergencyAcknowledgment(
                        target_id=target.target_id, method="ADMIN",
                        administrator_id=actor_id, administrator_at=now, reason=reason,
                    ))
            alert = db.session.execute(select(EmergencyCommand).where(
                EmergencyCommand.target_id == target.target_id, EmergencyCommand.kind == "ALERT",
            )).scalar_one()
            if alert.last_permit_at is None and not attempts_for_command(alert):
                release_target_reservation(target.target_id, "NEVER_PERMITTED", now=now)
            else:
                ensure_stop_command(target.target_id, actor_id=actor_id)
            results.append(project_target(target))
        result = {"broadcast_id": broadcast_id, "intent": intent, "targets": results}
        operation = EmergencyOperation(scope=scope, actor_id=actor_id, idempotency_key=key,
            request_fingerprint=fingerprint, broadcast_id=broadcast_id,
            target_id=target_id, result_summary=result)
        db.session.add(operation)
        db.session.flush()
        add_log(category="AUDIT", event_type="EMERGENCY_ADMIN_TERMINATION",
            source_key=f"em1_admin:{operation.operation_id}", actor_id=str(actor_id),
            resource_type="emergency_broadcast", resource_id=str(broadcast_id),
            details={"intent": intent, "reason": reason, "targets": results})
        db.session.commit()
        return result
    except IntegrityError as error:
        db.session.rollback()
        raise ConflictError("Concurrent termination operation conflicted") from error
    except Exception:
        db.session.rollback()
        raise


def recover_stop(command_id, *, actor_id, reason, idempotency_key):
    reason, key = _reason(reason), validate_idempotency_key(idempotency_key)
    fingerprint = hashlib.sha256(json.dumps([command_id, reason]).encode()).hexdigest()
    try:
        require_administrator(actor_id)
        identity = db.session.get(EmergencyCommand, command_id)
        if identity is None or identity.kind != "STOP":
            raise NotFoundError("STOP command not found")
        _, targets = _lock_broadcast(identity.target.broadcast_id)
        command = db.session.get(EmergencyCommand, command_id)
        target = next(t for t in targets if t.target_id == command.target_id)
        previous = _existing("COMMAND_RECOVERY", actor_id, key, fingerprint)
        if previous:
            result = previous.result_summary
            db.session.rollback()
            return result
        if (target.reservation_state != "UNRESOLVED"
                or target.administrative_intent not in ("RESOLVE", "CANCEL")
                or command.transmission_state not in ("REJECTED", "UNKNOWN")):
            raise ConflictError("STOP is not eligible for recovery")
        attempts = attempts_for_command(command)
        now = datetime.now(UTC)
        if any(a.acknowledged_at is None and _as_utc(a.permit_deadline) > now
               for a in attempts):
            raise ConflictError("An earlier STOP permit is still live")
        limit = len(attempts) + 1
        result = {"command_id": command_id, "status": "RETRY_READY", "attempt_limit": limit}
        operation = EmergencyOperation(scope="COMMAND_RECOVERY", actor_id=actor_id,
            idempotency_key=key, request_fingerprint=fingerprint,
            broadcast_id=target.broadcast_id, target_id=target.target_id,
            result_command_id=command_id, result_summary=result)
        db.session.add(operation)
        db.session.flush()
        transition_command(command, target, "RETRY_READY", recovery_operation=operation)
        add_log(category="AUDIT", event_type="EMERGENCY_STOP_RECOVERY_REQUESTED",
            source_key=f"em1_recovery_reason:{operation.operation_id}",
            actor_id=str(actor_id), resource_type="emergency_command",
            resource_id=str(command_id), details={"reason": reason, "attempt_limit": limit})
        db.session.commit()
        return result
    except IntegrityError as error:
        db.session.rollback()
        raise ConflictError("Concurrent recovery operation conflicted") from error
    except Exception:
        db.session.rollback()
        raise

