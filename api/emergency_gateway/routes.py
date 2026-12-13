"""Device-scoped EM1 gateway contracts; disabled outside isolated tests."""

from functools import wraps

from flask import Blueprint, current_app, request
from sqlalchemy.exc import SQLAlchemyError

from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
)
from api.security import device_required
from database.extensions import limiter
from services.emergency_gateway.acknowledgments import process_command_ack
from services.emergency_gateway.authorization import authorize_send
from services.emergency_gateway.claims import available_commands, claim_command
from services.emergency_gateway.physical import process_local_termination
from services.emergency_gateway.transmissions import record_transmission
from services.errors import ServiceError
from services.security.rate_limits import DEVICE, device_key_func
from simulation.access import simulation_enabled

em1_gateway_bp = Blueprint("em1_gateway", __name__, url_prefix="/api/gateway/devices")


def simulation_only(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not simulation_enabled():
            return error_response("Not found", 404)
        if (current_app.config.get("EM1_DEV_SIMULATION_ACTIVE") is True
                and kwargs.get("device_id") not in current_app.config.get(
                    "EM1_DEV_PROVISIONED_DEVICE_IDS", frozenset())):
            return error_response("Not found", 404)
        if request.content_length is not None and request.content_length > 1024:
            return error_response("EM1 request body exceeds 1024 bytes", 413)
        request.max_content_length = 1025
        if len(request.get_data(cache=True)) > 1024:
            return error_response("EM1 request body exceeds 1024 bytes", 413)
        request.max_content_length = 1024
        return view(*args, **kwargs)
    return wrapped


def _body(fields):
    if request.content_length is not None and request.content_length > 1024:
        return None, error_response("EM1 request body exceeds 1024 bytes", 413)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != set(fields):
        return None, error_response("Invalid EM1 request fields", 400)
    return data, None


def _run(operation, work):
    try:
        return success_response(work())
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response(operation, error)


@em1_gateway_bp.get("/<device_id>/emergency-commands/available")
@limiter.limit(DEVICE, key_func=device_key_func)
@simulation_only
@device_required
def available(device_id):
    try:
        limit = int(request.args.get("limit", "5"))
    except ValueError:
        return error_response("limit must be between 1 and 5", 400)
    return _run("em1.available", lambda: {"items": available_commands(device_id, limit=limit)})


@em1_gateway_bp.post("/<device_id>/emergency-commands/<int:command_id>/claim")
@limiter.limit(DEVICE, key_func=device_key_func)
@simulation_only
@device_required
def claim(device_id, command_id):
    data, error = _body(("bridge_id", "request_id", "expected_generation"))
    if error:
        return error
    return _run("em1.claim", lambda: claim_command(
        device_id, command_id, bridge_id=data["bridge_id"],
        request_id=data["request_id"],
        expected_generation=data["expected_generation"],
    ))


@em1_gateway_bp.post("/<device_id>/emergency-commands/<int:command_id>/authorize-send")
@limiter.limit(DEVICE, key_func=device_key_func)
@simulation_only
@device_required
def authorize(device_id, command_id):
    data, error = _body(("claim_token", "claim_generation", "challenge_frame_b64"))
    if error:
        return error
    return _run("em1.authorize", lambda: authorize_send(
        device_id, command_id, claim_token=data["claim_token"],
        claim_generation=data["claim_generation"],
        challenge_frame_b64=data["challenge_frame_b64"],
    ))


@em1_gateway_bp.post("/<device_id>/emergency-commands/<int:command_id>/transmissions")
@limiter.limit(DEVICE, key_func=device_key_func)
@simulation_only
@device_required
def transmission(device_id, command_id):
    fields = ("attempt_id", "claim_generation", "frame_sha256", "envelope")
    data, error = _body(fields)
    if error:
        return error
    result = _run("em1.transmission", lambda: record_transmission(
        device_id, command_id, attempt_id=data["attempt_id"],
        claim_generation=data["claim_generation"],
        frame_sha256=data["frame_sha256"], envelope=data["envelope"],
    ))
    if result[1] == 200 and result[0].json.get("conflict"):
        return result[0], 409
    return result


@em1_gateway_bp.post("/<device_id>/emergency-command-acks")
@limiter.limit(DEVICE, key_func=device_key_func)
@simulation_only
@device_required
def acknowledgment(device_id):
    data, error = _body(("frame_b64",))
    if error:
        return error
    result = _run("em1.ack", lambda: process_command_ack(device_id, data["frame_b64"]))
    if result[1] == 200 and result[0].json.get("conflict"):
        return result[0], 409
    return result


@em1_gateway_bp.post("/<device_id>/emergency-node-events")
@limiter.limit(DEVICE, key_func=device_key_func)
@simulation_only
@device_required
def node_event(device_id):
    data, error = _body(("frame_b64",))
    if error:
        return error
    result = _run("em1.node_event", lambda: process_local_termination(
        device_id, data["frame_b64"]
    ))
    if result[1] == 200 and result[0].json.get("conflict"):
        return result[0], 409
    return result
