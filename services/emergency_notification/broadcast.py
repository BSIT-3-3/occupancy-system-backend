from datetime import UTC, datetime

from flask import current_app
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyLegacyBlocker,
)
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.emergency_command.eligibility import check_exposure
from services.emergency_command.events import commit_events, lifecycle_hint
from services.emergency_notification.events import (
    build_delivery_event_payload,
    get_delivery_progress,
    publish_delivery_event,
)
from services.errors import ConflictError, InvalidReferenceError
from services.notification.notifications import (
    add_notification,
    build_notification_created_payload,
    publish_notification_created,
)


def _uncleared():
    return ~select(EmergencyLegacyBlocker.blocker_id).where(
        EmergencyLegacyBlocker.target_id == EmergencyBroadcastTarget.target_id,
        EmergencyLegacyBlocker.state == "CLEARED",
    ).exists()


def create_broadcast(
    *, message_text, target_room_ids, target_device_ids=(), created_by
):
    unique_device_ids = list(dict.fromkeys(target_device_ids))
    devices = (
        db.session.query(RoomDevice)
        .filter(or_(RoomDevice.device_id.in_(unique_device_ids),
                    RoomDevice.room_id.in_(target_room_ids)))
        .order_by(RoomDevice.device_id).with_for_update().populate_existing()
        .all()
    )
    device_map = {device.device_id: device for device in devices}
    invalid_device_ids = [
        device_id
        for device_id in unique_device_ids
        if device_id not in device_map
        or device_map[device_id].registration_status != "REGISTERED"
    ]
    if invalid_device_ids:
        raise InvalidReferenceError(
            "One or more target devices do not exist or are not registered",
            details={"invalid_device_ids": invalid_device_ids},
        )
    unique_room_ids = list(
        dict.fromkeys(
            [
                *target_room_ids,
                *(device_map[device_id].room_id for device_id in unique_device_ids),
            ]
        )
    )
    rooms = (db.session.query(Room).filter(Room.room_id.in_(unique_room_ids))
             .order_by(Room.room_id).with_for_update().populate_existing().all())
    room_map = {room.room_id: room for room in rooms}
    invalid_room_ids = [
        room_id
        for room_id in unique_room_ids
        if room_id not in room_map or not room_map[room_id].is_active
    ]
    if invalid_room_ids:
        raise InvalidReferenceError(
            "One or more target rooms do not exist or are inactive",
            details={"invalid_room_ids": invalid_room_ids},
        )

    try:
        selected_device_by_room = {d.room_id: d.device_id for d in devices}
        if current_app.config.get("EM1_DEV_SIMULATION_ACTIVE") is True:
            protected = current_app.config.get("EM1_DEV_PROVISIONED_DEVICE_IDS", frozenset())
            if any(selected_device_by_room.get(room_id) in protected
                   for room_id in unique_room_ids):
                raise ConflictError("Use the EM1 simulator route for provisioned Room Nodes")
        for room_id in sorted(unique_room_ids):
            check_exposure(room_id, selected_device_by_room.get(room_id))
        broadcast = EmergencyBroadcast(
            message_text=message_text, created_by=created_by, protocol_mode="LEGACY"
        )
        db.session.add(broadcast)
        db.session.flush()
        broadcast.targets = [
            EmergencyBroadcastTarget(
                room_id=room_id,
                recipient_device_id=selected_device_by_room.get(room_id),
                delivery_status="PENDING",
            )
            for room_id in unique_room_ids
        ]
        db.session.flush()
        for target in broadcast.targets:
            db.session.add(EmergencyLegacyBlocker(
                target_id=target.target_id, room_id=target.room_id,
                device_id=target.recipient_device_id, state="OPEN",
            ))
        changed_at = datetime.now(UTC)
        delivery_progress = get_delivery_progress(broadcast.broadcast_id)
        delivery_event_data = [
            build_delivery_event_payload(
                target_id=target.target_id,
                broadcast_id=broadcast.broadcast_id,
                room_id=target.room_id,
                device_id=target.recipient_device_id,
                previous_status=None,
                current_status=target.delivery_status,
                dispatched_at=target.dispatched_at,
                acknowledged_at=target.acknowledged_at,
                changed_at=changed_at,
                delivery_progress=delivery_progress,
            )
            for target in broadcast.targets
        ]
        add_log(
            category="EVENT",
            event_type="EMERGENCY_BROADCAST_CREATED",
            source_key=f"broadcast:{broadcast.broadcast_id}",
            actor_id=str(created_by),
            resource_type="emergency_broadcast",
            resource_id=str(broadcast.broadcast_id),
            details={"target_room_ids": unique_room_ids},
        )
        notification = add_notification(
            notification_type="EMERGENCY_BROADCAST",
            source_type="emergency_broadcast",
            source_id=broadcast.broadcast_id,
            message="Emergency broadcast created",
        )
        notification_event_data = build_notification_created_payload(notification)
        commit_events([lifecycle_hint(broadcast.broadcast_id, "LEGACY_PUBLISHED",
                                      [t.target_id for t in broadcast.targets])])
        publish_notification_created(notification_event_data)
        for event_data in delivery_event_data:
            publish_delivery_event(event_data)
        return broadcast
    except (ConflictError, SQLAlchemyError):
        db.session.rollback()
        raise


def record_dispatch(*, broadcast_id, room_id, device_id=None):
    """Mark one pending target dispatched without changing terminal states.

    Return the target's current status, or None when the pair was never targeted.
    A repeated report returns DISPATCHED and preserves the original timestamp.
    """
    try:
        recipient_filter = (
            or_(
                EmergencyBroadcastTarget.recipient_device_id.is_(None),
                EmergencyBroadcastTarget.recipient_device_id == device_id,
            )
            if device_id is not None
            else True
        )
        target_before = db.session.execute(
            select(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                EmergencyBroadcastTarget.delivery_status == "PENDING",
                recipient_filter,
            )
            .with_for_update()
        ).scalar_one_or_none()
        changed_at = datetime.now(UTC)
        result = db.session.execute(
            update(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                EmergencyBroadcastTarget.delivery_status == "PENDING",
                recipient_filter,
            )
            .values(delivery_status="DISPATCHED", dispatched_at=changed_at)
        )
        if result.rowcount:
            add_log(
                category="COMMUNICATION",
                event_type="BROADCAST_DISPATCHED",
                source_key=f"broadcast_dispatch:{broadcast_id}:{room_id}",
                room_id=room_id,
                device_id=device_id,
                resource_type="emergency_broadcast",
                resource_id=str(broadcast_id),
            )
            event_data = build_delivery_event_payload(
                target_id=target_before.target_id,
                broadcast_id=broadcast_id,
                room_id=room_id,
                device_id=device_id or target_before.recipient_device_id,
                previous_status="PENDING",
                current_status="DISPATCHED",
                dispatched_at=changed_at,
                acknowledged_at=target_before.acknowledged_at,
                changed_at=changed_at,
            )
            db.session.commit()
            publish_delivery_event(event_data)
            return "DISPATCHED"

        return db.session.execute(
            select(EmergencyBroadcastTarget.delivery_status).where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                recipient_filter,
            )
        ).scalar_one_or_none()
    except SQLAlchemyError:
        db.session.rollback()
        raise


def pending_for_device(device):
    return (
        db.session.query(EmergencyBroadcastTarget)
        .join(EmergencyBroadcast)
        .filter(
            EmergencyBroadcastTarget.room_id == device.room_id,
            EmergencyBroadcast.protocol_mode == "LEGACY",
            _uncleared(),
            EmergencyBroadcastTarget.delivery_status == "PENDING",
            or_(
                EmergencyBroadcastTarget.recipient_device_id.is_(None),
                EmergencyBroadcastTarget.recipient_device_id == device.device_id,
            ),
        )
        .order_by(EmergencyBroadcast.created_at, EmergencyBroadcast.broadcast_id)
        .all()
    )


def record_failure(*, broadcast_id, room_id, reason, device_id=None):
    try:
        recipient_filter = (
            or_(
                EmergencyBroadcastTarget.recipient_device_id.is_(None),
                EmergencyBroadcastTarget.recipient_device_id == device_id,
            )
            if device_id is not None
            else True
        )
        target_before = db.session.execute(
            select(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                EmergencyBroadcastTarget.delivery_status.in_(("PENDING", "DISPATCHED")),
                recipient_filter,
            )
            .with_for_update()
        ).scalar_one_or_none()
        previous_status = target_before.delivery_status if target_before else None
        changed_at = datetime.now(UTC)
        result = db.session.execute(
            update(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                EmergencyBroadcastTarget.delivery_status.in_(("PENDING", "DISPATCHED")),
                recipient_filter,
            )
            .values(delivery_status="FAILED", failure_reason=reason)
        )
        target = db.session.execute(
            select(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                recipient_filter,
            )
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if result.rowcount and target is not None:
            add_log(
                category="COMMUNICATION",
                event_type="BROADCAST_DELIVERY_FAILED",
                source_key=f"broadcast_failure:{target.target_id}",
                room_id=target.room_id,
                device_id=device_id,
                resource_type="emergency_broadcast",
                resource_id=str(broadcast_id),
            )
            notification = add_notification(
                notification_type="GATEWAY_COMMAND_FAILED",
                source_type="emergency_broadcast_target",
                source_id=target.target_id,
                room_id=target.room_id,
                message=f"Emergency delivery failed for room {target.room_id}: {reason}",
            )
            notification_event_data = build_notification_created_payload(notification)
            emergency_event_data = build_delivery_event_payload(
                target_id=target.target_id,
                broadcast_id=broadcast_id,
                room_id=target.room_id,
                device_id=device_id or target.recipient_device_id,
                previous_status=previous_status,
                current_status="FAILED",
                dispatched_at=target.dispatched_at,
                acknowledged_at=target.acknowledged_at,
                changed_at=changed_at,
            )
            db.session.commit()
            publish_notification_created(notification_event_data)
            publish_delivery_event(emergency_event_data)
        return target
    except SQLAlchemyError:
        db.session.rollback()
        raise


def record_acknowledgment(
    *, broadcast_id, room_id, allowed_prior_statuses, device_id=None
):
    """Acknowledge an existing target using the caller's agreed transition policy.

    The HTTP contract must decide which prior statuses are allowed. Repeated
    acknowledgments never replace the original acknowledgment timestamp.
    Return the target, or None when the broadcast-room pair does not exist.
    """
    allowed_prior_statuses = set(allowed_prior_statuses) - {"ACKNOWLEDGED"}
    try:
        recipient_filter = (
            or_(
                EmergencyBroadcastTarget.recipient_device_id.is_(None),
                EmergencyBroadcastTarget.recipient_device_id == device_id,
            )
            if device_id is not None
            else True
        )
        target_before = db.session.execute(
            select(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                EmergencyBroadcastTarget.delivery_status.in_(allowed_prior_statuses),
                recipient_filter,
            )
            .with_for_update()
        ).scalar_one_or_none()
        previous_status = target_before.delivery_status if target_before else None
        changed_at = datetime.now(UTC)
        result = db.session.execute(
            update(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                EmergencyBroadcastTarget.delivery_status.in_(allowed_prior_statuses),
                recipient_filter,
            )
            .values(delivery_status="ACKNOWLEDGED", acknowledged_at=changed_at)
        )
        if result.rowcount:
            add_log(
                category="COMMUNICATION",
                event_type="BROADCAST_ACKNOWLEDGED",
                source_key=f"broadcast_ack:{broadcast_id}:{room_id}",
                room_id=room_id,
                device_id=device_id,
                resource_type="emergency_broadcast",
                resource_id=str(broadcast_id),
            )
            event_data = build_delivery_event_payload(
                target_id=target_before.target_id,
                broadcast_id=broadcast_id,
                room_id=room_id,
                device_id=device_id or target_before.recipient_device_id,
                previous_status=previous_status,
                current_status="ACKNOWLEDGED",
                dispatched_at=target_before.dispatched_at,
                acknowledged_at=changed_at,
                changed_at=changed_at,
            )
            db.session.commit()
            publish_delivery_event(event_data)

        return db.session.execute(
            select(EmergencyBroadcastTarget)
            .where(
                EmergencyBroadcastTarget.broadcast_id == broadcast_id,
                EmergencyBroadcastTarget.broadcast.has(protocol_mode="LEGACY"),
                _uncleared(),
                EmergencyBroadcastTarget.room_id == room_id,
                recipient_filter,
            )
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
    except SQLAlchemyError:
        db.session.rollback()
        raise
