"""On-demand timeout reconciliation under device and command locks."""

from datetime import timedelta

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import EmergencyCommand
from services.activity_log.logs import add_log
from services.emergency_command.events import commit_events, lifecycle_hint
from services.emergency_command.transitions import (
    _as_utc,
    attempts_for_command,
    can_retry,
    transition_command,
)
from services.errors import ConflictError

from .config import settings, utc_now
from .locking import lock_command, lock_device


def reconcile_locked_command(context, *, now, cfg):
    command, target = context.command, context.target
    if target.reservation_state != "UNRESOLVED":
        return False
    state = command.transmission_state
    expired_alert = (command.kind == "ALERT" and command.expires_at is not None
                     and _as_utc(command.expires_at) <= now)
    if state in ("QUEUED", "RETRY_READY") and expired_alert:
        transition_command(command, target, "EXPIRED", now=now)
    elif state == "LEASED" and command.lease_expires_at is not None and (
        _as_utc(command.lease_expires_at) <= now
    ):
        if any(attempt.claim_generation == command.claim_generation
               for attempt in attempts_for_command(command)):
            raise ConflictError("Leased command has unexpected permit evidence")
        if expired_alert:
            destination = "EXPIRED"
        elif (command.kind == "ALERT" and not attempts_for_command(command)
              and target.administrative_intent is not None):
            destination = "CANCELLED"
        elif can_retry(command, target, now=now, max_attempts=cfg.max_attempts, allow_held=True):
            destination = "RETRY_READY"
        else:
            destination = "UNKNOWN"
        transition_command(command, target, destination, now=now,
                           max_attempts=cfg.max_attempts)
    elif state in ("PERMITTED", "SENT_UNCONFIRMED"):
        attempts = attempts_for_command(command)
        last = attempts[-1] if attempts else None
        if last is None or last.acknowledged_at is not None:
            return False
        if _as_utc(last.authorized_at) + timedelta(seconds=cfg.ack_seconds) > now:
            return False
        last.timed_out_at = last.timed_out_at or now
        if expired_alert:
            destination = "EXPIRED"
        elif can_retry(command, target, now=now, max_attempts=cfg.max_attempts, allow_held=True):
            destination = "RETRY_READY"
        else:
            destination = "UNKNOWN"
        transition_command(command, target, destination, now=now,
                           max_attempts=cfg.max_attempts)
    else:
        return False
    add_log(category="AUDIT", event_type="EMERGENCY_COMMAND_TIMEOUT_RECONCILED",
            source_key=f"em1_timeout:{command.command_id}:{command.version}",
            device_id=command.device_id, room_id=target.room_id,
            resource_type="emergency_command", resource_id=str(command.command_id),
            details={"previous_state": state, "new_state": command.transmission_state})
    return True


def reconcile_due_device(device_id: str):
    """Called by simulator polling; no background worker or radio side effect."""
    cfg, now = settings(), utc_now()
    try:
        lock_device(device_id)
        ids = db.session.execute(
            select(EmergencyCommand.command_id)
            .where(EmergencyCommand.device_id == device_id,
                   EmergencyCommand.target.has(reservation_state="UNRESOLVED"))
            .order_by(EmergencyCommand.command_id)
        ).scalars().all()
        hints = []
        for command_id in ids:
            context = lock_command(device_id, command_id)
            if reconcile_locked_command(context, now=now, cfg=cfg):
                hints.append(lifecycle_hint(context.target.broadcast_id, "TIMEOUT",
                                            [context.target.target_id]))
        commit_events(hints)
        return len(hints)
    except Exception:
        db.session.rollback()
        raise
