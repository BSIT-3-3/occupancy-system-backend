"""Loopback-only USB Room Node setup for the co-located Desktop and backend."""

from flask import current_app, request
from flask_jwt_extended import get_jwt_identity

from api.device_management.routes import device_management_bp
from api.responses import error_response, service_error_response, success_response
from api.security import admin_required
from database.extensions import limiter
from services.device import physical_onboarding
from services.device.physical_usb import UsbDiagnosticError
from services.errors import ServiceError
from services.security.rate_limits import READ, WRITE
from simulation.development import _database_identity


def _local_setup_enabled():
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return error_response("Physical USB setup requires the local backend computer", 403)
    if (current_app.config.get("DEVICE_PROVISIONING_API_ENABLED") is not True
            or current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
        return error_response("Physical USB setup is disabled", 503)
    try:
        identity = _database_identity()
        if not current_app.testing:
            url = current_app.config["SQLALCHEMY_DATABASE_URI"]
            if (url.database != identity["database"] or
                    url.host not in ("localhost", "127.0.0.1") or
                    url.port != identity["port"]):
                return error_response("Physical USB setup requires the paired local database", 503)
    except (TypeError, ValueError):
        return error_response("Physical USB setup requires the paired local database", 503)
    return None


@device_management_bp.get("/devices/physical-usb-ports")
@limiter.limit(READ)
@admin_required
def physical_usb_ports():
    """List local USB serial ports without opening them.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    responses:
      200: {description: Local serial port names and public descriptions}
      403: {description: Not called from the backend computer}
      503: {description: Local physical onboarding disabled}
    """
    blocked = _local_setup_enabled()
    if blocked:
        return blocked
    return success_response({"ports": physical_onboarding.available_ports()})


@device_management_bp.post("/devices/<device_id>/physical-usb-install")
@limiter.limit(WRITE)
@admin_required
def physical_usb_install(device_id):
    """Install staged credentials by USB and verify the Room Node radio key.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [port]
          properties:
            port: {type: string, maxLength: 128}
    responses:
      200: {description: Radio proof and private Gateway configuration ready; no secrets}
      400: {description: Invalid port selection}
      403: {description: Not a local administrator request}
      409: {description: Wrong device, setup conflict, or allowlisted USB and firmware diagnostic}
      503: {description: Local physical onboarding disabled}
    """
    blocked = _local_setup_enabled()
    if blocked:
        return blocked
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"port"}:
        return error_response("Select a USB serial port", 400)
    try:
        result = physical_onboarding.install(
            device_id, body["port"], actor_id=int(get_jwt_identity()))
        return success_response(result)
    except ServiceError as error:
        return service_error_response(error)
    except UsbDiagnosticError as error:
        # Only fixed firmware codes from physical_usb are safe to return to
        # the administrator. Arbitrary serial data and private material stay hidden.
        return error_response(str(error), 409)
    except (OSError, RuntimeError, UnicodeError, ValueError):
        # USB details and private configuration stay out of HTTP errors and logs.
        return error_response("USB setup failed. Check the selected Room Node, cable, and firmware, then retry the same setup.", 409)


@device_management_bp.post("/devices/<device_id>/physical-remote-usb-material")
@limiter.limit("6 per minute")
@admin_required
def physical_remote_usb_material(device_id):
    """Issue staged USB material for supervised installation over an SSH tunnel.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters: [{in: path, name: device_id, type: string, required: true}]
    responses:
      200: {description: Private staged USB material; no-store; development only}
      403: {description: Administrator and loopback required}
      409: {description: Enrollment or exposure conflict}
      503: {description: Remote USB provisioning disabled}
    """
    blocked = _local_setup_enabled()
    if blocked:
        return blocked
    if current_app.config.get("EM1_REMOTE_USB_PROVISIONING_ENABLED") is not True:
        return error_response("Remote USB provisioning is disabled", 503)
    if request.get_json(silent=True) != {}:
        return error_response("Empty JSON object required", 400)
    try:
        response = current_app.make_response(success_response(
            physical_onboarding.remote_usb_material(
                device_id, actor_id=int(get_jwt_identity()))))
        response.headers["Cache-Control"] = "no-store"
        return response
    except ServiceError as error:
        return service_error_response(error)


@device_management_bp.post("/devices/physical-gateway/presence")
@limiter.limit(WRITE)
@admin_required
def physical_gateway_presence():
    """Receive a non-safety Gateway routing status report from the local Bridge.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    responses:
      200: {description: Gateway routing report accepted}
      403: {description: Not a local administrator request}
      503: {description: Physical development setup disabled}
    """
    blocked = _local_setup_enabled()
    if blocked:
        return blocked
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"device_ids"}:
        return error_response("Invalid Gateway routing report", 400)
    try:
        return success_response(physical_onboarding.record_gateway_presence(
            body["device_ids"], actor_id=int(get_jwt_identity())))
    except ServiceError as error:
        return service_error_response(error)


@device_management_bp.get("/devices/<device_id>/physical-connection")
@limiter.limit(READ)
@admin_required
def physical_connection_status(device_id):
    """Read manifest, live Bridge routing, and actual node heartbeat separately.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    responses:
      200: {description: Non-secret physical connection status}
      404: {description: No active physical setup}
    """
    blocked = _local_setup_enabled()
    if blocked:
        return blocked
    try:
        return success_response(physical_onboarding.read_connection_status(
            device_id, actor_id=int(get_jwt_identity())))
    except ServiceError as error:
        return service_error_response(error)


@device_management_bp.post("/devices/<device_id>/physical-gateway/ensure")
@limiter.limit(WRITE)
@admin_required
def physical_gateway_ensure(device_id):
    """Idempotently restore a missing manifest from verified active credentials.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    responses:
      200: {description: Existing verified Gateway configuration is available}
      409: {description: Manifest conflict or missing verified credentials}
    """
    blocked = _local_setup_enabled()
    if blocked:
        return blocked
    try:
        return success_response(physical_onboarding.ensure_gateway_manifest(
            device_id, actor_id=int(get_jwt_identity())))
    except ServiceError as error:
        return service_error_response(error)
    except (OSError, ValueError):
        return error_response("Private Gateway configuration could not be restored", 409)
