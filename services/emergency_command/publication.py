"""Atomic internal EM1 publication; deliberately not registered as an API."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyOperation,
)
from services.activity_log.logs import add_log
from services.emergency_protocol.frames import FrameError
from services.emergency_protocol.keys import RadioKeyProvider
from services.emergency_protocol.validation import encode_alert_message
from services.errors import ConflictError, InvalidReferenceError

from .commands import create_alert_command
from .eligibility import (
    lock_selected_devices,
    normalize_room_ids,
    require_administrator,
    validate_locked_devices,
)
from .events import commit_events, delivery_snapshot, lifecycle_hint
from .idempotency import (
    existing_publication,
    publication_fingerprint,
    validate_idempotency_key,
)


def publish_em1(
    *, message_text: str, target_room_ids, actor_id: int,
    idempotency_key: str, key_provider: RadioKeyProvider, supersedes_broadcast_id=None,
) -> EmergencyBroadcast:
    """Create all reservations and ALERTs in one transaction or none.

    The caller must not have uncommitted unrelated work in this scoped session.
    No route calls this function until a later reviewed phase enables EM1.
    """
    try:
        payload = encode_alert_message(message_text)
    except FrameError as error:
        raise InvalidReferenceError(str(error)) from error
    if not message_text.strip():
        raise InvalidReferenceError("Emergency message must contain visible text")
    room_ids = normalize_room_ids(target_room_ids)
    key = validate_idempotency_key(idempotency_key)
    if supersedes_broadcast_id is not None and (
        type(supersedes_broadcast_id) is not int or supersedes_broadcast_id < 1
    ):
        raise InvalidReferenceError("Invalid original broadcast")
    fingerprint = publication_fingerprint(message_text, room_ids, supersedes_broadcast_id)

    try:
        require_administrator(actor_id)
        existing_id = existing_publication(actor_id, key, fingerprint)
        if existing_id is not None:
            db.session.rollback()
            return db.session.get(EmergencyBroadcast, existing_id)

        devices = lock_selected_devices(room_ids)
        # Recheck immediately after row locks: an identical competing request
        # may already own the reservation this request is about to inspect.
        existing_id = existing_publication(actor_id, key, fingerprint)
        if existing_id is not None:
            db.session.rollback()
            return db.session.get(EmergencyBroadcast, existing_id)
        validate_locked_devices(room_ids, devices, key_provider)

        if supersedes_broadcast_id is not None:
            source = db.session.scalar(select(EmergencyBroadcast).where(
                EmergencyBroadcast.broadcast_id == supersedes_broadcast_id,
                EmergencyBroadcast.protocol_mode == "EM1").with_for_update())
            if source is None or not db.session.scalar(select(EmergencyOperation.operation_id).where(
                    EmergencyOperation.broadcast_id == supersedes_broadcast_id,
                    EmergencyOperation.scope == "CANCEL_BROADCAST")):
                raise ConflictError("Prepare correction before publishing")
            if db.session.scalar(select(EmergencyBroadcastTarget.target_id).where(
                    EmergencyBroadcastTarget.broadcast_id == supersedes_broadcast_id,
                    EmergencyBroadcastTarget.reservation_state.is_distinct_from("RELEASED"))):
                raise ConflictError("Original emergency remains unresolved")
            if db.session.scalar(select(EmergencyBroadcast.broadcast_id).where(
                    EmergencyBroadcast.supersedes_broadcast_id == supersedes_broadcast_id)):
                raise ConflictError("A replacement already exists")
        now = datetime.now(UTC)
        broadcast = EmergencyBroadcast(
            message_text=message_text, created_by=actor_id,
            supersedes_broadcast_id=supersedes_broadcast_id,
            protocol_mode="EM1", schedule_state="ACTIVE", published_at=now,
        )
        db.session.add(broadcast)
        db.session.flush()
        command_ids = []
        target_ids = []
        for device in devices:
            target = EmergencyBroadcastTarget(
                broadcast=broadcast, room_id=device.room_id,
                recipient_device_id=device.device_id,
                reservation_state="UNRESOLVED", delivery_status="PENDING",
            )
            db.session.add(target)
            db.session.flush()
            command = create_alert_command(target, payload, now)
            target_ids.append(target.target_id)
            command_ids.append(command.command_id)
        operation = EmergencyOperation(
            scope="PUBLISH", actor_id=actor_id, idempotency_key=key,
            request_fingerprint=fingerprint, broadcast_id=broadcast.broadcast_id,
            result_summary={"target_ids": target_ids, "alert_command_ids": command_ids},
        )
        db.session.add(operation)
        add_log(
            category="AUDIT", event_type="EMERGENCY_EM1_PUBLISHED",
            source_key=f"em1_publish:{broadcast.broadcast_id}",
            actor_id=str(actor_id), resource_type="emergency_broadcast",
            resource_id=str(broadcast.broadcast_id),
            details={"target_room_ids": list(room_ids), "target_ids": target_ids,
                     "alert_command_ids": command_ids},
        )
        hints = [lifecycle_hint(broadcast.broadcast_id, "PUBLISHED", target_ids)]
        if supersedes_broadcast_id:
            hints.append(lifecycle_hint(supersedes_broadcast_id, "CORRECTED"))
        commit_events(hints, [delivery_snapshot(t, None) for t in broadcast.targets])
        return broadcast
    except IntegrityError as error:
        db.session.rollback()
        # A distinct request can race on the operation key even with disjoint devices.
        existing_id = existing_publication(actor_id, key, fingerprint)
        if existing_id is not None:
            return db.session.get(EmergencyBroadcast, existing_id)
        raise ConflictError("Emergency publication conflicts with current reservations") from error
    except Exception:
        db.session.rollback()
        raise
