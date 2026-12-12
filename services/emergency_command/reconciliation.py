"""Evidence-backed reconciliation of legacy targets, including unpinned history."""

from flask import current_app
from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcastTarget,
    EmergencyLegacyBlocker,
)
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.emergency_gateway.config import utc_now
from services.errors import ConflictError, InvalidReferenceError, NotFoundError

from .eligibility import legacy_exposures, require_administrator
from .events import lifecycle_hint
from .operations import audited_action


def list_exposures(*, actor_id):
    require_administrator(actor_id)
    rows = db.session.execute(legacy_exposures().order_by(EmergencyBroadcastTarget.target_id))
    return {"items": [
        {"target_id": t.target_id, "broadcast_id": t.broadcast_id,
         "blocker_id": b.blocker_id if b else None, "room_id": t.room_id,
         "device_id": t.recipient_device_id, "scope": "DEVICE" if t.recipient_device_id else "ROOM",
         "delivery_status": t.delivery_status, "state": "OPEN"}
        for t, b in rows]}


def reconcile(target_id, *, actor_id, reason, idempotency_key, evidence_kind, evidence_reference):
    if (evidence_kind not in ("NEVER_SENT", "STOP_ACK", "LOCAL_REPORT")
            or not isinstance(evidence_reference, str) or not evidence_reference.strip()
            or len(evidence_reference) > 120):
        raise InvalidReferenceError("A supported evidence kind and reference are required")
    reference = evidence_reference.strip()

    def apply(reason):
        identity = db.session.get(EmergencyBroadcastTarget, target_id)
        if identity is None or identity.broadcast.protocol_mode != "LEGACY":
            raise NotFoundError("Legacy target not found")
        criterion = (RoomDevice.device_id == identity.recipient_device_id
                     if identity.recipient_device_id else RoomDevice.room_id == identity.room_id)
        db.session.execute(select(RoomDevice).where(criterion)
            .order_by(RoomDevice.device_id).with_for_update()).scalars().all()
        db.session.execute(select(Room).where(Room.room_id == identity.room_id)
                           .with_for_update()).scalar_one()
        target = db.session.execute(select(EmergencyBroadcastTarget)
            .where(EmergencyBroadcastTarget.target_id == target_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one()
        blocker = db.session.scalar(select(EmergencyLegacyBlocker)
            .where(EmergencyLegacyBlocker.target_id == target_id).with_for_update()
            .execution_options(populate_existing=True))
        if blocker and (blocker.state != "OPEN" or blocker.device_id != target.recipient_device_id
                        or blocker.room_id != target.room_id):
            raise ConflictError("Legacy exposure already cleared or attribution mismatch")
        if evidence_kind == "NEVER_SENT" and (
            target.dispatched_at or target.acknowledged_at
            or target.delivery_status in ("DISPATCHED", "ACKNOWLEDGED")
        ):
            raise ConflictError("Delivery history contradicts NEVER_SENT")
        verifier = current_app.config.get("EM1_LEGACY_EVIDENCE_VERIFIER")
        if not callable(verifier) or verifier(
            kind=evidence_kind, reference=reference, target_id=target_id,
            broadcast_id=target.broadcast_id, room_id=target.room_id,
            device_id=target.recipient_device_id,
        ) is not True:
            raise ConflictError("Trusted legacy evidence could not be verified")
        if not blocker:
            blocker = EmergencyLegacyBlocker(target_id=target_id, room_id=target.room_id,
                                              device_id=target.recipient_device_id)
            db.session.add(blocker)
        blocker.state = "CLEARED"
        blocker.cleared_at = utc_now()
        blocker.cleared_by = actor_id
        blocker.reason = reason
        blocker.evidence_kind = evidence_kind
        blocker.evidence_reference = reference
        db.session.flush()
        result = {"target_id": target_id, "blocker_id": blocker.blocker_id,
                  "state": blocker.state, "device_id": blocker.device_id,
                  "room_id": blocker.room_id, "evidence_kind": evidence_kind,
                  "evidence_reference": reference, "cleared_by": actor_id,
                  "cleared_at": blocker.cleared_at.isoformat()}
        return result, lifecycle_hint(target.broadcast_id, "LEGACY_RECONCILED", [target_id])

    return audited_action("LEGACY_RECONCILE", actor_id, idempotency_key, reason,
                          [target_id, evidence_kind, reference], apply)
