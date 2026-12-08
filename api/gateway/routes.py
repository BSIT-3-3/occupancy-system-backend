from datetime import UTC, datetime

from flask import Blueprint, request
from sqlalchemy.exc import SQLAlchemyError

from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
)
from database.extensions import limiter
from services.device.heartbeat import record_heartbeat
from services.errors import ServiceError
from services.gateway.messages import record_gateway_occupancy
from services.security.gateway_auth import gateway_required
from services.security.rate_limits import DEVICE, gateway_key_func

gateway_bp = Blueprint("gateway", __name__, url_prefix="/api/gateway")


@gateway_bp.post("/messages")
@limiter.limit(DEVICE, key_func=gateway_key_func)
@gateway_required
def receive_gateway_message():
    """Accept a forwarded occupancy event from the authenticated Gateway.
    ---
    tags:
      - Gateway
    consumes:
      - application/json
    parameters:
      - in: header
        name: X-Gateway-Key
        type: string
        required: true
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [gateway_id, device_id, event_type, occupancy_status, timestamp]
          properties:
            gateway_id:
              type: string
            device_id:
              type: string
            event_type:
              type: string
            occupancy_status:
              type: string
              enum: [AVAILABLE, OCCUPIED]
            timestamp:
              type: string
              format: date-time
    responses:
      201:
        description: Occupancy event stored and room status updated
      200:
        description: Exact duplicate already processed
      400:
        description: Invalid request
      401:
        description: Invalid Gateway credentials
      403:
        description: Device or room inactive
      409:
        description: Stale occupancy message
    """
    if not request.is_json:
        return error_response("Request must use JSON format", 400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error_response("Invalid JSON request body", 400)

    required = (
        "gateway_id",
        "device_id",
        "event_type",
        "occupancy_status",
        "timestamp",
    )
    missing = [
        field
        for field in required
        if not isinstance(data.get(field), str) or not data[field].strip()
    ]
    if missing:
        return error_response("Missing required fields", 400, fields=missing)
    unsupported = set(data) - set(required)
    if unsupported:
        return error_response("Unsupported fields", 400, fields=sorted(unsupported))

    for field, max_length in (
        ("gateway_id", 50),
        ("device_id", 20),
        ("event_type", 30),
    ):
        data[field] = data[field].strip()
        if len(data[field]) > max_length:
            return error_response(
                f"{field} must not exceed {max_length} characters", 400
            )
    status = data["occupancy_status"].strip().upper()
    if status not in {"AVAILABLE", "OCCUPIED"}:
        return error_response(
            "Invalid occupancy_status", 400, allowed_values=["AVAILABLE", "OCCUPIED"]
        )
    try:
        occurred_at = datetime.fromisoformat(data["timestamp"].strip())
        if occurred_at.tzinfo is None:
            raise ValueError("timezone required")
    except ValueError:
        return error_response(
            "Invalid timestamp. Use ISO 8601 format with timezone.", 400
        )

    try:
        event, duplicate = record_gateway_occupancy(
            {
                "device_id": data["device_id"],
                "event_type": data["event_type"],
                "occupancy_status": status,
                "occurred_at": occurred_at.astimezone(UTC),
            },
        )
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("gateway.message", error)

    return success_response(
        {
            "message": "Gateway message already processed"
            if duplicate
            else "Gateway message processed successfully",
            "gateway_id": data["gateway_id"],
            "event": {
                "occupancy_event_id": event.occupancy_event_id,
                "room_id": event.room_id,
                "device_id": event.device_id,
                "event_type": event.event_type,
                "occupancy_status": event.occupancy_status,
                "occurred_at": event.occurred_at.isoformat(),
            },
        },
        200 if duplicate else 201,
    )


@gateway_bp.post("/devices/<device_id>/heartbeat")
@limiter.limit(DEVICE, key_func=gateway_key_func)
@gateway_required
def gateway_device_heartbeat(device_id):
    """Record communication from a registered device forwarded by the Gateway.
    ---
    tags:
      - Gateway
    parameters:
      - in: path
        name: device_id
        type: string
        required: true
      - in: header
        name: X-Gateway-Key
        type: string
        required: true
    responses:
      200:
        description: Device marked ONLINE
      401:
        description: Invalid Gateway credentials
      403:
        description: Device or room inactive
    """
    if not device_id or len(device_id) > 20:
        return error_response("Invalid device_id", 400)
    if request.content_length:
        return error_response("Heartbeat must not include a request body", 400)
    try:
        device = record_heartbeat(device_id)
        return success_response(
            {
                "device_id": device.device_id,
                "current_status": device.current_status,
                "last_communication_at": device.last_communication_at.isoformat(),
            }
        )
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("gateway.heartbeat", error)
