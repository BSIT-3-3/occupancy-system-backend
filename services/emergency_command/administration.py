"""Administrator EM1 termination orchestration; no publication or transport."""
import hashlib
import json
from datetime import UTC, datetime

from flask import current_app
from sqlalchemy import func, select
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
from services.emergency_gateway.config import utc_now
from services.errors import (
    ConflictError,
    InvalidReferenceError,
    NotFoundError,
    ServiceError,
)

from .commands import ensure_stop_command
from .eligibility import require_administrator, validate_locked_devices
from .events import commit_events, commit_target, lifecycle_hint
from .idempotency import validate_idempotency_key
from .reservations import release_target_reservation
from .transitions import _as_utc, attempts_for_command, can_retry, transition_command

DEFAULT_TERMINATION_REASON = (
    "System-generated: administrator confirmed emergency termination without an optional reason."
)


def _reason(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise InvalidReferenceError("Reason must contain 1–500 characters")
    return value.strip()


def _optional_reason(value):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 500:
        raise InvalidReferenceError("Reason must be a string of at most 500 characters")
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
    stop = next((c for c in commands if c.kind == "STOP"), None)
    actions, reasons = [], []
    if target.reservation_state == "RELEASED":
        reasons.append("FINALIZED")
    elif target.administrative_intent is None:
        actions.extend(["RESOLVE", "CANCEL"])
    else:
        reasons.append("TERMINATION_PENDING")
        now = utc_now()
        if (stop and stop.transmission_state in ("UNKNOWN", "REJECTED")
                and not any(a.acknowledged_at is None
                            and _as_utc(a.permit_deadline) > now
                            for a in attempts_for_command(stop))):
            actions.append("RECOVER_STOP")
    return {
        "room_id": target.room_id, "version": target.version,
        "available_actions": actions, "conflict_reasons": reasons,
        "intent_at": _as_utc(target.intent_at).isoformat() if target.intent_at else None,
        "finalized_at": _as_utc(target.finalized_at).isoformat() if target.finalized_at else None,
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
                      "state": c.transmission_state,
                      "expires_at": _as_utc(c.expires_at).isoformat() if c.expires_at else None,
                      "attempts": [{"ordinal": a.ordinal, "tx": a.transmission_result,
                                    "ack": a.ack_result, "ack_at": (
                                        _as_utc(a.acknowledged_at).isoformat()
                                        if a.acknowledged_at else None)}
                                   for a in attempts_for_command(c)]} for c in commands],
    }


def validate_resume(pending, *, lock, now):
    if any(t.administrative_intent for t in pending):
        raise ConflictError("Termination is already pending")
    devices = [db.session.get(RoomDevice, t.recipient_device_id) for t in pending]
    if any(d is None or d.room_id != t.room_id for d, t in zip(devices, pending, strict=True)):
        raise ConflictError("Pinned Room Node assignment changed")
    try:
        validate_locked_devices(tuple(t.room_id for t in pending), devices,
            current_app.config.get("EM1_RADIO_KEY_PROVIDER"), lock=lock,
            own_targets={t.recipient_device_id:t.target_id for t in pending})
    except ServiceError as error:
        raise ConflictError(str(error)) from error
    if not any(a.kind == "ALERT" and a.transmission_state in (
            "QUEUED", "RETRY_READY", "PERMITTED", "SENT_UNCONFIRMED")
            and can_retry(a, t, now=now, allow_held=True,
                          max_attempts=current_app.config.get("EM1_MAX_ATTEMPTS", 3))
            for t in pending for a in t.commands):
        raise ConflictError("No eligible unexpired ALERT remains")


def read_broadcast(broadcast_id, *, actor_id):
    require_administrator(actor_id)
    broadcast = db.session.get(EmergencyBroadcast, broadcast_id)
    if broadcast is None or broadcast.protocol_mode != "EM1":
        raise NotFoundError("EM1 broadcast not found")
    targets = sorted(broadcast.targets, key=lambda t: t.target_id)
    pending = [t for t in targets if t.reservation_state == "UNRESOLVED"]
    actions, reasons = [], []
    if pending:
        if any(t.administrative_intent is None for t in pending):
            actions.extend(("RESOLVE_ALL", "CANCEL_ALL"))
        if broadcast.schedule_state == "ACTIVE":
            actions.append("HOLD")
        elif broadcast.schedule_state == "HELD":
            try:
                validate_resume(pending, lock=False, now=utc_now())
            except ConflictError as error:
                reasons.append(str(error))
            else:
                actions.append("RESUME")
        reasons.append("ORIGINAL_UNRESOLVED")
    successor = db.session.scalar(select(EmergencyBroadcast.broadcast_id).where(
        EmergencyBroadcast.supersedes_broadcast_id == broadcast_id))
    prepared = db.session.scalar(select(EmergencyOperation.operation_id).where(
        EmergencyOperation.broadcast_id == broadcast_id,
        EmergencyOperation.scope == "CANCEL_BROADCAST")) is not None
    if successor:
        reasons.append("ALREADY_CORRECTED")
    elif not prepared:
        actions.append("PREPARE_CORRECTION")
    if prepared and pending:
        reasons.append("CORRECTION_PENDING")
    return {"broadcast_id": broadcast_id, "schedule_state": broadcast.schedule_state,
            "version": broadcast.version, "message_text": broadcast.message_text,
            "supersedes_broadcast_id": broadcast.supersedes_broadcast_id,
            "replacement_broadcast_id": successor,
            "correction_ready": prepared and not pending and successor is None,
            "available_actions": actions, "conflict_reasons": reasons,
            "targets": [project_target(t) for t in targets]}


def list_broadcasts(*, actor_id, limit=25, offset=0, schedule_state=None):
    """Bounded, deterministic EM1 history without radio or claim evidence."""
    require_administrator(actor_id)
    if (type(limit) is not int or not 1 <= limit <= 100
            or type(offset) is not int or not 0 <= offset <= 100000
            or schedule_state not in (None, "ACTIVE", "HELD", "CLOSED")):
        raise InvalidReferenceError("Invalid EM1 history pagination or schedule filter")
    selection = select(EmergencyBroadcast).where(EmergencyBroadcast.protocol_mode == "EM1")
    if schedule_state is not None:
        selection = selection.where(EmergencyBroadcast.schedule_state == schedule_state)
    total = db.session.scalar(select(func.count()).select_from(selection.subquery()))
    broadcasts = db.session.execute(selection.order_by(
        EmergencyBroadcast.broadcast_id.desc()).limit(limit).offset(offset)).scalars().all()
    ids = [item.broadcast_id for item in broadcasts]
    targets = db.session.execute(select(EmergencyBroadcastTarget).where(
        EmergencyBroadcastTarget.broadcast_id.in_(ids))).scalars().all() if ids else []
    successors = dict(db.session.execute(select(
        EmergencyBroadcast.supersedes_broadcast_id, EmergencyBroadcast.broadcast_id).where(
            EmergencyBroadcast.supersedes_broadcast_id.in_(ids))).all()) if ids else {}
    grouped = {identifier: [] for identifier in ids}
    for target in targets:
        grouped[target.broadcast_id].append(target)

    def counts(rows, field, values):
        return {value.lower(): sum(getattr(row, field) == value for row in rows)
                for value in values}

    items = []
    for broadcast in broadcasts:
        rows = grouped[broadcast.broadcast_id]
        if rows and all(row.reservation_state == "RELEASED" for row in rows):
            outcomes = {row.final_outcome for row in rows}
            lifecycle_status = ("Cancelled" if outcomes == {"CANCELLED"} else
                                "Resolved" if outcomes == {"RESOLVED"} else "Completed")
        elif any(row.reservation_state == "UNRESOLVED" and
                 row.administrative_intent is not None and any(
                     command.kind == "STOP" and command.transmission_state in
                     ("UNKNOWN", "REJECTED") for command in row.commands) for row in rows):
            lifecycle_status = "Termination unconfirmed"
        elif any(row.reservation_state == "UNRESOLVED" and row.administrative_intent
                 is not None for row in rows):
            lifecycle_status = "Termination pending"
        elif any(any(command.kind == "ALERT" and command.transmission_state in
                     ("UNKNOWN", "REJECTED") for command in row.commands) for row in rows):
            lifecycle_status = "Delivery unconfirmed"
        elif any(row.delivery_status == "ACKNOWLEDGED" for row in rows):
            lifecycle_status = "Emergency active"
        else:
            lifecycle_status = "Awaiting delivery"
        items.append({
            "broadcast_id": broadcast.broadcast_id, "protocol_mode": "EM1",
            "message_text": broadcast.message_text,
            "schedule_state": broadcast.schedule_state, "version": broadcast.version,
            "created_at": _as_utc(broadcast.created_at).isoformat(),
            "created_by": broadcast.created_by,
            "supersedes_broadcast_id": broadcast.supersedes_broadcast_id,
            "replacement_broadcast_id": successors.get(broadcast.broadcast_id),
            "target_count": len(rows),
            "lifecycle_status": lifecycle_status,
            "delivery_counts": counts(rows, "delivery_status",
                                      ("PENDING", "DISPATCHED", "ACKNOWLEDGED", "FAILED")),
            "unresolved_count": sum(row.reservation_state == "UNRESOLVED" for row in rows),
            "released_count": sum(row.reservation_state == "RELEASED" for row in rows),
            "termination_pending_count": sum(row.reservation_state == "UNRESOLVED"
                                             and row.administrative_intent is not None for row in rows),
            "outcome_counts": counts(rows, "final_outcome", ("RESOLVED", "CANCELLED")),
        })
    return {"items": items, "total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(items) < total}


def terminate(broadcast_id, *, target_id=None, intent, actor_id, reason, idempotency_key,
              correction=False, expected_version=None):
    if correction and (intent != "CANCEL" or target_id is not None
                       or type(expected_version) is not int or expected_version < 1):
        raise InvalidReferenceError("Correction requires an expected broadcast version")
    if intent not in ("RESOLVE", "CANCEL"):
        raise InvalidReferenceError("Unsupported termination operation")
    reason = _reason(reason) if correction else _optional_reason(reason)
    recorded_reason = reason or DEFAULT_TERMINATION_REASON
    key = validate_idempotency_key(idempotency_key)
    scope = intent + ("_ALL" if target_id is None else "_TARGET")
    if correction:
        scope = "CANCEL_BROADCAST"
    fields = [broadcast_id, target_id, intent, reason]
    if correction:
        fields.append(expected_version)
    fingerprint = hashlib.sha256(json.dumps(
        fields, separators=(",", ":")
    ).encode()).hexdigest()
    try:
        require_administrator(actor_id)
        broadcast, targets = _lock_broadcast(broadcast_id)
        previous = _existing(scope, actor_id, key, fingerprint)
        if previous:
            result = previous.result_summary
            db.session.rollback()
            return result
        if correction:
            if broadcast.version != expected_version:
                raise ConflictError("Broadcast version changed")
            if db.session.scalar(select(EmergencyOperation.operation_id).where(
                    EmergencyOperation.scope == scope, EmergencyOperation.broadcast_id == broadcast_id)):
                raise ConflictError("Correction already prepared")
        if target_id is not None:
            targets = [t for t in targets if t.target_id == target_id]
            if not targets:
                raise NotFoundError("Target not found in broadcast")
        now, results, changed = datetime.now(UTC), [], []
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
                changed.append(target.target_id)
                target.version += 1
            if intent == "RESOLVE":
                acknowledgment = db.session.execute(select(EmergencyAcknowledgment).where(
                    EmergencyAcknowledgment.target_id == target.target_id,
                    EmergencyAcknowledgment.method == "ADMIN",
                )).scalar_one_or_none()
                if acknowledgment is None:
                    db.session.add(EmergencyAcknowledgment(
                        target_id=target.target_id, method="ADMIN",
                        administrator_id=actor_id, administrator_at=now,
                        reason=recorded_reason,
                    ))
            alert = db.session.execute(select(EmergencyCommand).where(
                EmergencyCommand.target_id == target.target_id, EmergencyCommand.kind == "ALERT",
            )).scalar_one()
            if alert.last_permit_at is None and not attempts_for_command(alert):
                release_target_reservation(target.target_id, "NEVER_PERMITTED", now=now)
            else:
                ensure_stop_command(target.target_id, actor_id=actor_id)
            results.append(project_target(target))
        if changed or correction:
            broadcast.version += 1
        result = {"broadcast_id": broadcast_id, "intent": intent, "targets": results,
                  "version": broadcast.version}
        if correction:
            result["correction_ready"] = all(t.reservation_state == "RELEASED" for t in targets)
        operation = EmergencyOperation(scope=scope, actor_id=actor_id, idempotency_key=key,
            request_fingerprint=fingerprint, broadcast_id=broadcast_id,
            target_id=target_id, result_summary=result)
        db.session.add(operation)
        db.session.flush()
        add_log(category="AUDIT", event_type="EMERGENCY_ADMIN_TERMINATION",
            source_key=f"em1_admin:{operation.operation_id}", actor_id=str(actor_id),
            resource_type="emergency_broadcast", resource_id=str(broadcast_id),
            details={"intent": intent, "reason": recorded_reason,
                     "reason_source": ("SYSTEM_GENERATED" if not reason or
                                       reason == DEFAULT_TERMINATION_REASON
                                       else "ADMINISTRATOR"),
                     "targets": results})
        commit_events([lifecycle_hint(broadcast_id, "CORRECTION_PREPARED" if correction else intent,
                                      changed)] if changed or correction else [])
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
        now = utc_now()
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
        commit_target(target, "STOP_RECOVERY")
        return result
    except IntegrityError as error:
        db.session.rollback()
        raise ConflictError("Concurrent recovery operation conflicted") from error
    except Exception:
        db.session.rollback()
        raise

