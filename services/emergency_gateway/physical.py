"""Authenticated local termination reports and signed report receipts."""

import hashlib

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyCommand,
)
from services.activity_log.logs import add_log
from services.emergency_command.events import commit_target
from services.emergency_command.reservations import release_target_reservation
from services.emergency_command.transitions import attempts_for_command
from services.emergency_protocol.authentication import AuthenticationError
from services.emergency_protocol.constants import Opcode
from services.emergency_protocol.frames import (
    Frame,
    FrameError,
    decode_authenticated_frame,
    encode_authenticated_frame,
    parse_unverified_frame,
)
from services.emergency_protocol.validation import decode_event_identity
from services.errors import (
    ConflictError,
    InvalidCredentialsError,
    InvalidReferenceError,
)

from .codec import frame_from_base64, frame_to_base64
from .config import settings, utc_now
from .locking import lock_command


def process_local_termination(device_id: str, frame_b64: str):
    raw = frame_from_base64(frame_b64)
    try:
        unverified, _ = parse_unverified_frame(raw)
    except FrameError as error:
        raise InvalidReferenceError("Malformed physical report") from error
    if unverified.opcode is not Opcode.LOCAL_TERMINATED:
        raise InvalidReferenceError("LOCAL_TERMINATED opcode is required")
    cfg, now = settings(), utc_now()
    try:
        context = lock_command(device_id, unverified.command_id)
        if context.command.kind != "ALERT":
            raise ConflictError("Physical report must identify original ALERT")
        try:
            frame = decode_authenticated_frame(
                raw, device_id=device_id,
                expected_radio_address=context.device.radio_address,
                key_provider=cfg.key_provider,
            )
        except AuthenticationError as error:
            raise InvalidCredentialsError("Invalid radio authentication") from error
        except FrameError as error:
            raise InvalidReferenceError("Malformed physical report") from error
        attempts = attempts_for_command(context.command)
        if not attempts:
            raise ConflictError("Physical report has no authorized ALERT history")
        epoch, sequence = decode_event_identity(frame.payload)
        digest = hashlib.sha256(raw).hexdigest()
        receipt = encode_authenticated_frame(
            Frame(opcode=Opcode.REPORT_RECEIPT, key_id=frame.key_id,
                  radio_address=context.device.radio_address,
                  command_id=frame.command_id,
                  freshness_token=frame.freshness_token, payload=frame.payload),
            device_id=device_id,
            expected_radio_address=context.device.radio_address,
            key_provider=cfg.key_provider,
        )
        prior_event = db.session.execute(
            select(EmergencyAcknowledgment).where(
                EmergencyAcknowledgment.method == "PHYSICAL",
                EmergencyAcknowledgment.device_id == device_id,
                EmergencyAcknowledgment.boot_epoch == epoch,
                EmergencyAcknowledgment.local_event_seq == sequence,
            ).with_for_update()
        ).scalar_one_or_none()
        prior_target = db.session.execute(
            select(EmergencyAcknowledgment).where(
                EmergencyAcknowledgment.method == "PHYSICAL",
                EmergencyAcknowledgment.target_id == context.target.target_id,
            ).with_for_update()
        ).scalar_one_or_none()
        prior = prior_event or prior_target
        if prior is not None:
            if (prior.target_id == context.target.target_id
                    and prior.alert_command_id == frame.command_id
                    and prior.authenticated_frame_sha256 == digest):
                result = {"alert_command_id": frame.command_id, "duplicate": True,
                          "resolution_pending":
                          context.target.reservation_state == "UNRESOLVED",
                          "report_receipt_frame_b64": frame_to_base64(receipt)}
                db.session.rollback()
                return result
            add_log(category="AUDIT", event_type="EMERGENCY_PHYSICAL_REPORT_CONFLICT",
                    device_id=device_id, room_id=context.target.room_id,
                    resource_type="emergency_command", resource_id=str(frame.command_id),
                    details={"boot_epoch": epoch, "local_event_seq": sequence})
            db.session.commit()
            return {"alert_command_id": frame.command_id, "conflict": True}
        db.session.add(EmergencyAcknowledgment(
            target_id=context.target.target_id, method="PHYSICAL",
            device_id=device_id, alert_command_id=frame.command_id,
            boot_epoch=epoch, local_event_seq=sequence,
            radio_key_id=frame.key_id, authenticated_frame_sha256=digest,
        ))
        db.session.flush()
        pending_remote = context.target.administrative_intent is not None or (
            db.session.execute(select(EmergencyCommand.command_id).where(
                EmergencyCommand.target_id == context.target.target_id,
                EmergencyCommand.kind == "STOP",
            )).first() is not None
        )
        if not pending_remote and context.target.reservation_state == "UNRESOLVED":
            release_target_reservation(context.target.target_id,
                                       "PHYSICAL_REPORT", now=now)
        add_log(category="AUDIT", event_type="EMERGENCY_PHYSICAL_REPORT_VERIFIED",
                source_key=f"em1_physical:{device_id}:{epoch}:{sequence}",
                device_id=device_id, room_id=context.target.room_id,
                resource_type="emergency_command", resource_id=str(frame.command_id),
                details={"boot_epoch": epoch, "local_event_seq": sequence,
                         "remote_stop_pending": pending_remote})
        result = {"alert_command_id": frame.command_id, "duplicate": False,
                  "resolution_pending":
                  context.target.reservation_state == "UNRESOLVED",
                  "report_receipt_frame_b64": frame_to_base64(receipt)}
        commit_target(context.target, "PHYSICAL_REPORT")
        return result
    except IntegrityError as error:
        db.session.rollback()
        raise ConflictError("Physical report identity already recorded") from error
    except Exception:
        db.session.rollback()
        raise
