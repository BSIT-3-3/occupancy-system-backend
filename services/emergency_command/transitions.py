"""Central EM1 command state graph and internal transition preconditions."""

from datetime import UTC, datetime

from sqlalchemy import func, select

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyCommandAttempt,
    EmergencyOperation,
)
from services.activity_log.logs import add_log
from services.errors import ConflictError, InvalidReferenceError

from .eligibility import require_administrator

SIMULATION_MAX_ATTEMPTS = 3


def _as_utc(value):
    """SQLite test timestamps may be naive; PostgreSQL returns aware values."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

TRANSITIONS = {
    "QUEUED": frozenset({"LEASED", "CANCELLED", "EXPIRED"}),
    "LEASED": frozenset({"PERMITTED", "RETRY_READY", "UNKNOWN", "CANCELLED", "EXPIRED"}),
    "PERMITTED": frozenset({"SENT_UNCONFIRMED", "RETRY_READY", "UNKNOWN",
                             "ACK_ACTIVATED", "ACK_STOPPED", "REJECTED", "EXPIRED"}),
    "SENT_UNCONFIRMED": frozenset({"RETRY_READY", "UNKNOWN", "ACK_ACTIVATED",
                                    "ACK_STOPPED", "REJECTED", "EXPIRED"}),
    "RETRY_READY": frozenset({"LEASED", "CANCELLED", "EXPIRED", "ACK_ACTIVATED",
                               "ACK_STOPPED", "REJECTED"}),
    "UNKNOWN": frozenset({"RETRY_READY", "ACK_ACTIVATED", "ACK_STOPPED",
                            "REJECTED", "EXPIRED"}),
    "EXPIRED": frozenset({"ACK_ACTIVATED", "REJECTED"}),
    "ACK_ACTIVATED": frozenset(),
    "ACK_STOPPED": frozenset(),
    "REJECTED": frozenset({"RETRY_READY"}),
    "CANCELLED": frozenset(),
}


def attempts_for_command(command):
    """Read current persisted attempts, including ones staged after relationship load."""
    return db.session.execute(
        select(EmergencyCommandAttempt)
        .where(EmergencyCommandAttempt.command_id == command.command_id)
        .order_by(EmergencyCommandAttempt.ordinal)
    ).scalars().all()


def fence_alert_claim(command):
    if command.kind != "ALERT" or command.transmission_state != "LEASED" or any(
        a.claim_generation == command.claim_generation for a in attempts_for_command(command)
    ):
        raise ConflictError("Only an unpermitted ALERT lease can be fenced")
    command.claim_generation += 1
    command.claim_token_hash = command.lease_owner = command.lease_expires_at = None
    command.transmission_state = "RETRY_READY"
    command.version += 1


def can_retry(command, target, *, now=None, max_attempts=SIMULATION_MAX_ATTEMPTS,
              allow_held=False):
    now = now or datetime.now(UTC)
    if type(max_attempts) is not int or max_attempts < 1:
        raise InvalidReferenceError("Maximum attempts must be positive")
    recovery_count = db.session.execute(
        select(func.count(EmergencyOperation.operation_id)).where(
            EmergencyOperation.scope == "COMMAND_RECOVERY",
            EmergencyOperation.result_command_id == command.command_id,
        )
    ).scalar_one()
    recovery = db.session.execute(
        select(EmergencyOperation).where(
            EmergencyOperation.scope == "COMMAND_RECOVERY",
            EmergencyOperation.result_command_id == command.command_id,
        ).order_by(EmergencyOperation.operation_id.desc())
    ).scalars().first()
    budget = max_attempts + recovery_count
    if recovery and recovery.result_summary and "attempt_limit" in recovery.result_summary:
        budget = recovery.result_summary["attempt_limit"]
    return (
        target.reservation_state == "UNRESOLVED"
        and len(attempts_for_command(command)) < budget
        and (command.kind == "STOP" or _as_utc(command.expires_at) > now)
        and (command.kind == "STOP" or target.administrative_intent is None)
        and (command.kind == "STOP" or target.broadcast.schedule_state == "ACTIVE"
             or (allow_held and target.broadcast.schedule_state == "HELD"))
    )


def transition_command(
    command, target, destination: str, *, now=None,
    verified_attempt=None, recovery_operation=None,
    max_attempts=SIMULATION_MAX_ATTEMPTS,
):
    """Apply an internal state change; never consumes an untrusted radio report.

    Later verification services must authenticate and correlate an ACK before
    setting attempt evidence and passing it here. This function does not do so.
    """
    now = now or datetime.now(UTC)
    source = command.transmission_state
    if command.target_id != target.target_id or command.device_id != target.recipient_device_id:
        raise ConflictError("Command and pinned target do not match")
    if target.broadcast.protocol_mode != "EM1" or target.reservation_state != "UNRESOLVED":
        raise ConflictError("Command target is no longer an unresolved EM1 target")
    if destination not in TRANSITIONS.get(source, ()):
        raise ConflictError(f"Invalid emergency command transition: {source} to {destination}")
    attempts = attempts_for_command(command)
    last = attempts[-1] if attempts else None
    if destination == "LEASED" and (
        not can_retry(command, target, now=now, max_attempts=max_attempts)
        or command.claim_generation <= 0
        or not command.lease_owner
        or not command.claim_token_hash
        or len(command.claim_token_hash) != 64
        or command.lease_expires_at is None
        or _as_utc(command.lease_expires_at) <= now
    ):
        raise ConflictError("Current claim lease or retry eligibility is missing")
    if destination == "PERMITTED" and (
        last is None or command.last_permit_at is None
        or last.claim_generation != command.claim_generation
        or command.last_permit_deadline is None
        or _as_utc(command.last_permit_deadline) <= now
        or _as_utc(command.last_permit_deadline) != _as_utc(last.permit_deadline)
        or command.lease_expires_at is None
        or _as_utc(command.lease_expires_at) <= now
        or _as_utc(last.permit_deadline) <= now
        or (command.kind == "ALERT" and not can_retry(
            command, target, now=now, max_attempts=max_attempts + 1
        ))
    ):
        raise ConflictError("Send permit evidence or current claim is missing")
    if destination == "SENT_UNCONFIRMED" and (
        last is None or last.transmission_result != "SENT"
        or last.transmitted_at is None or command.sent_at is None
    ):
        raise ConflictError("Transmission report evidence is missing")
    if destination in ("RETRY_READY", "UNKNOWN") and source not in ("UNKNOWN", "REJECTED"):
        if source == "LEASED":
            if command.lease_expires_at is None or _as_utc(command.lease_expires_at) > now:
                raise ConflictError("Claim lease has not expired")
        elif (last is None or (last.timed_out_at is None
                              and last.transmission_result != "ERROR")):
            raise ConflictError("Timeout or radio error evidence is missing")
        if destination == "RETRY_READY" and not can_retry(
                command, target, now=now, max_attempts=max_attempts, allow_held=True):
            raise ConflictError("Retry limit, expiry, or scheduling policy blocks retry")
        if (destination == "UNKNOWN" and len(attempts) < max_attempts
                and can_retry(command, target, now=now, max_attempts=max_attempts)):
            raise ConflictError("Retry remains eligible; UNKNOWN is premature")
    if source in ("UNKNOWN", "REJECTED") and destination == "RETRY_READY":
        if source == "REJECTED" and command.kind != "STOP":
            raise ConflictError("Only a rejected STOP supports operator recovery")
        if (recovery_operation is None or recovery_operation.operation_id is None
                or recovery_operation.scope != "COMMAND_RECOVERY"
                or recovery_operation.result_command_id != command.command_id
                or db.session.get(
                    EmergencyOperation, recovery_operation.operation_id
                ) is not recovery_operation):
            raise ConflictError("Audited command recovery operation is required")
        if command.kind == "ALERT" and _as_utc(command.expires_at) <= now:
            raise ConflictError("Expired ALERT cannot be recovered for sending")
        require_administrator(recovery_operation.actor_id)
        add_log(
            category="AUDIT", event_type="EMERGENCY_COMMAND_RECOVERED",
            source_key=f"em1_recovery:{recovery_operation.operation_id}",
            actor_id=str(recovery_operation.actor_id),
            room_id=target.room_id, device_id=target.recipient_device_id,
            resource_type="emergency_command", resource_id=str(command.command_id),
            details={"previous_state": source},
        )
    if destination in ("ACK_ACTIVATED", "ACK_STOPPED", "REJECTED"):
        expected = {
            "ACK_ACTIVATED": "ACTIVATED",
            "ACK_STOPPED": "STOPPED",
        }.get(destination)
        if ((destination == "ACK_ACTIVATED" and command.kind != "ALERT")
                or (destination == "ACK_STOPPED" and command.kind != "STOP")
                or verified_attempt is None
                or verified_attempt.command_id != command.command_id
                or verified_attempt not in attempts
                or verified_attempt.ack_frame_sha256 is None
                or verified_attempt.acknowledged_at is None
                or (expected is not None and verified_attempt.ack_result != expected)
                or (destination == "REJECTED" and verified_attempt.ack_result not in (
                    "REJECTED_CAPACITY", "REJECTED_BUSY"
                ))):
            raise ConflictError("Matching verified acknowledgment evidence is required")
        command.acknowledged_at = command.acknowledged_at or verified_attempt.acknowledged_at
    if destination == "CANCELLED" and (command.last_permit_at is not None or attempts):
        raise ConflictError("Permitted command cannot be cancelled as never sent")
    if destination == "EXPIRED" and (
        command.kind != "ALERT" or command.expires_at is None
        or _as_utc(command.expires_at) > now
    ):
        raise ConflictError("Only an expired ALERT can enter EXPIRED")
    if destination in ("RETRY_READY", "UNKNOWN", "CANCELLED", "EXPIRED"):
        command.claim_generation += 1
        command.claim_token_hash = None
        command.lease_owner = None
        command.lease_expires_at = None
    command.transmission_state = destination
    command.version += 1
    return command
