from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import SQLAlchemyError

from api.authentication.validation import validate_json_request, validate_string_field
from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
)
from api.security import admin_required
from database.extensions import db, limiter
from database.models.emergency_broadcast import EmergencyBroadcast
from services.emergency_notification.broadcast import (
    create_broadcast,
    pending_for_device,
    record_acknowledgment,
    record_dispatch,
    record_failure,
)
from services.errors import InactiveDeviceError, ServiceError
from services.security.device_auth import get_registered_device
from services.security.gateway_auth import gateway_required
from services.security.rate_limits import DEVICE, READ, WRITE, gateway_key_func

emergency_broadcast_bp = Blueprint(
    "emergency_broadcast", __name__, url_prefix="/api/admin"
)
emergency_broadcast_api_bp = Blueprint(
    "emergency_broadcast_api", __name__, url_prefix="/api"
)
emergency_broadcast_gateway_bp = Blueprint(
    "emergency_broadcast_gateway", __name__, url_prefix="/api/gateway"
)


def _broadcast_dict(broadcast):
    return {
        "broadcast_id": broadcast.broadcast_id,
        "message_text": broadcast.message_text,
        "created_by": broadcast.created_by,
        "created_at": broadcast.created_at.isoformat()
        if broadcast.created_at
        else None,
        "targets": [
            {
                "target_id": target.target_id,
                "room_id": target.room_id,
                "recipient_device_id": target.recipient_device_id,
                "delivery_status": target.delivery_status,
                "dispatched_at": target.dispatched_at.isoformat()
                if target.dispatched_at
                else None,
                "acknowledged_at": target.acknowledged_at.isoformat()
                if target.acknowledged_at
                else None,
                "failure_reason": target.failure_reason,
            }
            for target in broadcast.targets
        ],
    }


@emergency_broadcast_bp.post("/emergency-broadcasts")
@emergency_broadcast_api_bp.post("/emergencies")
@limiter.limit(WRITE)
@admin_required
def create_emergency_broadcast():
    """Create an emergency broadcast for selected rooms.
    ---
    tags:
      - Emergency Broadcast
    security:
      - Bearer: []
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [message_text, confirmed]
          properties:
            message_text:
              type: string
              maxLength: 500
            target_room_ids:
              type: array
              items:
                type: integer
            target_device_ids:
              type: array
              items:
                type: string
            confirmed:
              type: boolean
              description: Set true only after administrator confirms in the desktop
    responses:
      201:
        description: Broadcast and target records created
      400:
        description: Invalid message or room selection
      401:
        description: Authentication required
      403:
        description: Administrator access required
    """
    data, error = validate_json_request(["message_text", "confirmed"])
    if error:
        return error

    unsupported = set(data) - {
        "message_text",
        "target_room_ids",
        "target_device_ids",
        "confirmed",
    }
    if unsupported:
        return error_response("Unsupported fields", 400, fields=sorted(unsupported))

    message_text, error = validate_string_field(data, "message_text")
    if error:
        return error
    if len(message_text) > 500:
        return error_response("message_text must not exceed 500 characters", 400)

    if data["confirmed"] is not True:
        return error_response("Broadcast confirmation is required", 400)

    room_ids = data.get("target_room_ids", [])
    device_ids = data.get("target_device_ids", [])
    if not isinstance(room_ids, list) or any(
        type(room_id) is not int or room_id <= 0 for room_id in room_ids
    ):
        return error_response("target_room_ids must be a list of room IDs", 400)
    if not isinstance(device_ids, list) or any(
        not isinstance(device_id, str) or not device_id.strip()
        for device_id in device_ids
    ):
        return error_response("target_device_ids must be a list of device IDs", 400)
    if not room_ids and not device_ids:
        return error_response("At least one room or device must be selected", 400)

    try:
        broadcast = create_broadcast(
            message_text=message_text,
            target_room_ids=room_ids,
            target_device_ids=[device_id.strip() for device_id in device_ids],
            created_by=int(get_jwt_identity()),
        )
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.create", error)

    return success_response(_broadcast_dict(broadcast), 201)


@emergency_broadcast_bp.get("/emergency-broadcasts")
@emergency_broadcast_api_bp.get("/emergencies")
@limiter.limit(READ)
@admin_required
def list_emergency_broadcasts():
    try:
        broadcasts = EmergencyBroadcast.query.order_by(
            EmergencyBroadcast.broadcast_id.desc()
        ).all()
        return success_response([_broadcast_dict(item) for item in broadcasts])
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.list", error)


@emergency_broadcast_bp.get("/emergency-broadcasts/<int:broadcast_id>")
@emergency_broadcast_api_bp.get("/emergencies/<int:broadcast_id>")
@limiter.limit(READ)
@admin_required
def get_emergency_broadcast(broadcast_id):
    try:
        broadcast = db.session.get(EmergencyBroadcast, broadcast_id)
        if broadcast is None:
            return error_response("Emergency broadcast not found", 404)
        return success_response(_broadcast_dict(broadcast))
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.get", error)


def _gateway_device(device_id):
    device = get_registered_device(device_id)
    if device.room is None or not device.room.is_active:
        raise InactiveDeviceError("Device is not registered to an active room")
    return device


@emergency_broadcast_gateway_bp.get("/devices/<device_id>/emergency-broadcasts/pending")
@limiter.limit(DEVICE, key_func=gateway_key_func)
@gateway_required
def get_pending_broadcasts(device_id):
    try:
        device = _gateway_device(device_id)
        items = pending_for_device(device)
        return success_response(
            {
                "items": [
                    {
                        "broadcast_id": item.broadcast_id,
                        "target_id": item.target_id,
                        "room_id": item.room_id,
                        "device_id": device.device_id,
                        "message_text": item.broadcast.message_text,
                    }
                    for item in items
                ]
            }
        )
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.pending", error)


@emergency_broadcast_gateway_bp.post(
    "/devices/<device_id>/emergency-broadcasts/<int:broadcast_id>/dispatch"
)
@limiter.limit(DEVICE, key_func=gateway_key_func)
@gateway_required
def report_broadcast_dispatch(device_id, broadcast_id):
    if request.content_length:
        return error_response("Dispatch report must not include a request body", 400)
    try:
        device = _gateway_device(device_id)
        status = record_dispatch(
            broadcast_id=broadcast_id,
            room_id=device.room_id,
            device_id=device.device_id,
        )
        if status is None:
            return error_response("Broadcast target not found", 404)
        return success_response(
            {
                "broadcast_id": broadcast_id,
                "room_id": device.room_id,
                "device_id": device.device_id,
                "delivery_status": status,
            }
        )
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.dispatch", error)


@emergency_broadcast_gateway_bp.post(
    "/devices/<device_id>/emergency-broadcasts/<int:broadcast_id>/result"
)
@limiter.limit(DEVICE, key_func=gateway_key_func)
@gateway_required
def report_broadcast_failure(device_id, broadcast_id):
    data, error = validate_json_request(("status", "reason"))
    if error:
        return error
    if set(data) != {"status", "reason"} or data["status"] != "FAILED":
        return error_response("Only a FAILED result with a reason is supported", 400)
    reason, error = validate_string_field(data, "reason")
    if error:
        return error
    if len(reason) > 250:
        return error_response("reason must not exceed 250 characters", 400)
    try:
        device = _gateway_device(device_id)
        target = record_failure(
            broadcast_id=broadcast_id,
            room_id=device.room_id,
            reason=reason,
            device_id=device.device_id,
        )
        if target is None:
            return error_response("Broadcast target not found", 404)
        if target.delivery_status == "ACKNOWLEDGED":
            return error_response("Broadcast target already acknowledged", 409)
        return success_response(
            {
                "broadcast_id": broadcast_id,
                "room_id": device.room_id,
                "delivery_status": target.delivery_status,
                "failure_reason": target.failure_reason,
            }
        )
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.failure", error)


@emergency_broadcast_gateway_bp.post(
    "/emergency-broadcasts/<int:broadcast_id>/acknowledgments"
)
@limiter.limit(DEVICE, key_func=gateway_key_func)
@gateway_required
def acknowledge_emergency_broadcast(broadcast_id):
    """Record a Room Node's confirmed receipt, forwarded by the Gateway.
    ---
    tags:
      - Emergency Broadcast
    parameters:
      - in: path
        name: broadcast_id
        type: integer
        required: true
      - in: header
        name: X-Gateway-Key
        type: string
        required: true
        description: Shared Gateway credential
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [device_id]
          properties:
            device_id:
              type: string
              maxLength: 20
    responses:
      200:
        description: Target acknowledged, including safe retries
      400:
        description: Invalid request body
      401:
        description: Invalid Gateway credentials
      403:
        description: Device is not registered
      404:
        description: Broadcast or target room not found
      409:
        description: Target has failed
    """
    data, error = validate_json_request(("device_id",))
    if error:
        return error

    unsupported = set(data) - {"device_id"}
    if unsupported:
        return error_response("Unsupported fields", 400, fields=sorted(unsupported))

    device_id, error = validate_string_field(data, "device_id")
    if error:
        return error
    if len(device_id) > 20:
        return error_response("device_id must not exceed 20 characters", 400)

    try:
        device = _gateway_device(device_id)
        target = record_acknowledgment(
            broadcast_id=broadcast_id,
            room_id=device.room_id,
            allowed_prior_statuses={"PENDING", "DISPATCHED"},
            device_id=device.device_id,
        )
        if target is None:
            if db.session.get(EmergencyBroadcast, broadcast_id) is None:
                return error_response("Emergency broadcast not found", 404)
            return error_response("Broadcast target not found", 404)
        if target.delivery_status == "FAILED":
            return error_response("Broadcast target has failed", 409)
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("emergency_broadcast.acknowledge", error)

    return success_response(
        {
            "broadcast_id": target.broadcast_id,
            "room_id": target.room_id,
            "device_id": device.device_id,
            "delivery_status": target.delivery_status,
            "acknowledged_at": target.acknowledged_at.isoformat(),
        }
    )
