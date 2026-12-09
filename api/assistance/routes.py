from datetime import UTC, datetime

from flask import Blueprint, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from api.responses import service_error_response
from api.security import admin_required, device_required
from database.extensions import db, limiter
from database.models.assistance_request import AssistanceRequest
from database.models.room import Room
from services.activity_log.logs import add_log
from services.errors import ServiceError
from services.notification.notifications import (
    add_notification,
    build_notification_created_payload,
    publish_notification_created,
)
from realtime.event_names import ASSISTANCE_CREATED, ASSISTANCE_UPDATED
from realtime.publisher import publish_admin_event
from services.security.device_auth import get_registered_device
from services.security.rate_limits import ASSISTANCE, READ, WRITE

assistance_bp = Blueprint("assistance", __name__)


def request_to_dict(item):
    return {
        "assistance_request_id": item.assistance_request_id,
        "room_id": item.room_id,
        "device_id": item.device_id,
        "status": item.status,
        "requested_at": (item.requested_at.isoformat() if item.requested_at else None),
        "acknowledged_at": (
            item.acknowledged_at.isoformat() if item.acknowledged_at else None
        ),
        "resolved_at": (item.resolved_at.isoformat() if item.resolved_at else None),
        "remarks": item.remarks,
        "admin_notes": item.admin_notes,
    }


def assistance_event_payload(item, room, *, previous_status=None, updated_at=None):
    def utc_isoformat(value):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        else:
            value = value.astimezone(UTC)
        return value.isoformat()

    return {
        "assistance_request_id": item.assistance_request_id,
        "room_id": item.room_id,
        "room_number": room.room_number,
        "device_id": item.device_id,
        "status": item.status,
        "previous_status": previous_status,
        "requested_at": utc_isoformat(item.requested_at),
        "acknowledged_at": utc_isoformat(item.acknowledged_at),
        "resolved_at": utc_isoformat(item.resolved_at),
        "updated_at": utc_isoformat(updated_at),
    }


# CREATE: Receive a new assistance request
@assistance_bp.post("/assistance-requests")
@limiter.limit(ASSISTANCE)
@device_required
def create_assistance_request():
    """Receive a Room Node's assistance request through the Gateway.
    ---
    tags: [Assistance]
    consumes: [application/json]
    parameters:
      - in: header
        name: X-Device-Key
        type: string
        required: true
        description: Credential provisioned for the device_id in this request
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [device_id]
          properties:
            room_id: {type: integer}
            device_id: {type: string}
            remarks: {type: string}
    responses:
      201: {description: Assistance request stored}
      400: {description: Invalid request or device-room association}
      401: {description: Invalid Gateway credentials}
      403: {description: Device or room is inactive}
      500: {description: Database operation failed}
    """
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required"}), 400

    room_id = data.get("room_id")
    device_id = data.get("device_id")

    if not isinstance(device_id, str) or not device_id.strip():
        return jsonify({"error": "device_id is required"}), 400

    if room_id is not None and (type(room_id) is not int or room_id <= 0):
        return jsonify({"error": "room_id must be an integer"}), 400

    if (
        "remarks" in data
        and data["remarks"] is not None
        and not isinstance(data["remarks"], str)
    ):
        return jsonify({"error": "remarks must be a string or null"}), 400

    try:
        device = get_registered_device(device_id.strip())
        room = db.session.get(Room, room_id if room_id is not None else device.room_id)

        if room is None:
            return jsonify({"error": "Room not found"}), 400

        if not room.is_active:
            return jsonify({"error": "Room is inactive"}), 403

        if device.room_id != room.room_id:
            return jsonify({"error": "The device does not belong to this room"}), 400

        item = AssistanceRequest(
            room_id=room.room_id,
            device_id=device.device_id,
            status="PENDING",
            remarks=data.get("remarks"),
        )

        db.session.add(item)
        db.session.flush()
        add_log(
            category="EVENT",
            event_type="ASSISTANCE_REQUESTED",
            source_key=f"assistance:{item.assistance_request_id}",
            room_id=room.room_id,
            device_id=device.device_id,
            resource_type="assistance_request",
            resource_id=str(item.assistance_request_id),
        )
        notification = add_notification(
            notification_type="ASSISTANCE_REQUESTED",
            source_type="assistance_request",
            source_id=item.assistance_request_id,
            room_id=room.room_id,
            message=f"Assistance requested in room {room.room_number}",
        )
        notification_event_data = build_notification_created_payload(notification)
        event_data = assistance_event_payload(item, room)
        db.session.commit()
        publish_admin_event(ASSISTANCE_CREATED, event_data)
        publish_notification_created(notification_event_data)

        return jsonify(request_to_dict(item)), 201

    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Database operation failed"}), 500


# READ ALL: Retrieve assistance requests
@assistance_bp.get("/assistance-requests")
@limiter.limit(READ)
@admin_required
def get_assistance_requests():
    """List assistance requests.
    ---
    tags: [Assistance]
    security:
      - Bearer: []
    responses:
      200: {description: Assistance request history}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      500: {description: Database operation failed}
    """
    try:
        items = AssistanceRequest.query.filter(AssistanceRequest.deleted_at.is_(None)).order_by(
            AssistanceRequest.requested_at.desc()
        ).all()
        return jsonify([request_to_dict(item) for item in items]), 200

    except SQLAlchemyError:
        return jsonify({"error": "Database operation failed"}), 500


# READ ONE: Retrieve a specific request
@assistance_bp.get("/assistance-requests/<int:request_id>")
@limiter.limit(READ)
@admin_required
def get_assistance_request(request_id):
    """Get one assistance request.
    ---
    tags: [Assistance]
    security:
      - Bearer: []
    parameters:
      - in: path
        name: request_id
        type: integer
        required: true
    responses:
      200: {description: Assistance request details}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: Assistance request not found}
      500: {description: Database operation failed}
    """
    try:
        item = db.session.get(AssistanceRequest, request_id)

        if item is None or item.deleted_at is not None:
            return jsonify({"error": "Assistance request not found"}), 404

        return jsonify(request_to_dict(item)), 200

    except SQLAlchemyError:
        return jsonify({"error": "Database operation failed"}), 500


# UPDATE: Move an assistance request through its workflow
@assistance_bp.put("/assistance-requests/<int:request_id>")
@limiter.limit(WRITE)
@admin_required
def update_assistance_request(request_id):
    """Acknowledge or resolve an assistance request.
    ---
    tags: [Assistance]
    security:
      - Bearer: []
    consumes: [application/json]
    parameters:
      - in: path
        name: request_id
        type: integer
        required: true
      - in: body
        name: body
        required: true
        schema:
          type: object
          properties:
            status: {type: string, enum: [ACKNOWLEDGED, RESOLVED]}
            admin_notes: {type: string, description: Administrator notes; original device remarks are read-only}
    responses:
      200: {description: Assistance request updated}
      400: {description: Invalid input or status transition}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: Assistance request not found}
      500: {description: Database operation failed}
    """
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required"}), 400

    allowed_fields = {"status", "admin_notes"}
    unknown_fields = set(data.keys()) - allowed_fields

    if unknown_fields:
        return jsonify(
            {
                "error": "Unsupported fields",
                "fields": sorted(unknown_fields),
            }
        ), 400

    if not data:
        return jsonify({"error": "At least one field is required"}), 400

    if "status" in data and (
        not isinstance(data["status"], str) or not data["status"].strip()
    ):
        return jsonify({"error": "status must be a non-empty string"}), 400

    if "admin_notes" in data and (
        data["admin_notes"] is not None and not isinstance(data["admin_notes"], str)
    ):
        return jsonify({"error": "admin_notes must be a string or null"}), 400

    if isinstance(data.get("admin_notes"), str) and len(data["admin_notes"]) > 2000:
        return jsonify({"error": "admin_notes must not exceed 2000 characters"}), 400

    try:
        item = db.session.get(AssistanceRequest, request_id)

        if item is None or item.deleted_at is not None:
            return jsonify({"error": "Assistance request not found"}), 404

        previous_status = item.status
        previous_admin_notes = item.admin_notes
        updated_at = None

        if "status" in data:
            new_status = data["status"].strip().upper()
            current_status = item.status.upper()

            allowed_transitions = {
                "PENDING": "ACKNOWLEDGED",
                "ACKNOWLEDGED": "RESOLVED",
            }

            if new_status != current_status:
                expected_status = allowed_transitions.get(current_status)

                if new_status != expected_status:
                    return jsonify(
                        {
                            "error": "Invalid status transition",
                            "current_status": current_status,
                            "requested_status": new_status,
                        }
                    ), 400

                now = datetime.now(UTC)
                updated_at = now

                if new_status == "ACKNOWLEDGED":
                    item.acknowledged_at = now

                elif new_status == "RESOLVED":
                    item.resolved_at = now

                item.status = new_status

        if "admin_notes" in data:
            item.admin_notes = data["admin_notes"]

        meaningful_update = (
            item.status != previous_status
            or item.admin_notes != previous_admin_notes
        )
        event_data = None
        if meaningful_update:
            updated_at = updated_at or datetime.now(UTC)
            room = db.session.get(Room, item.room_id)
            event_data = assistance_event_payload(
                item,
                room,
                previous_status=previous_status,
                updated_at=updated_at,
            )

        db.session.commit()
        if event_data is not None:
            publish_admin_event(ASSISTANCE_UPDATED, event_data)

        return jsonify(request_to_dict(item)), 200

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Database operation failed"}), 500


@assistance_bp.delete("/assistance-requests/<int:request_id>")
@limiter.limit(WRITE)
@admin_required
def delete_assistance_request(request_id):
    """Soft-delete an assistance request while retaining its event and audit history.
    ---
    tags: [Assistance]
    security:
      - Bearer: []
    parameters:
      - in: path
        name: request_id
        type: integer
        required: true
    responses:
      200: {description: Assistance request deleted}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: Assistance request not found}
      500: {description: Database operation failed}
    """
    try:
        item = db.session.get(AssistanceRequest, request_id)
        if item is None or item.deleted_at is not None:
            return jsonify({"error": "Assistance request not found"}), 404
        item.deleted_at = datetime.now(UTC)
        db.session.commit()
        return jsonify({"message": "Assistance request deleted", "assistance_request_id": request_id}), 200
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Database operation failed"}), 500
