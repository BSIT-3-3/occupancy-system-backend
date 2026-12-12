from api.assistance.routes import assistance_bp
from api.authentication.routes import auth_bp
from api.dashboard.routes import dashboard_bp
from api.device_management.routes import device_management_bp
from api.device_monitoring.routes import device_monitoring_bp
from api.emergency_command.routes import em1_admin_bp
from api.emergency_gateway.routes import em1_gateway_bp
from api.emergency_notification.routes import (
    emergency_broadcast_api_bp,
    emergency_broadcast_bp,
    emergency_broadcast_gateway_bp,
)
from api.gateway.routes import gateway_bp
from api.general.routes import general_bp
from api.logs.routes import logs_bp
from api.notifications.routes import notifications_bp
from api.occupancy.routes import occupancy_bp
from api.profiles.routes import profiles_bp
from api.roles.routes import roles_bp
from api.room_management.routes import room_management_bp
from api.users.routes import users_bp
from services.activity_log.request_logging import register_request_logging


def register_blueprints(app):
    for blueprint in (
        general_bp,
        dashboard_bp,
        logs_bp,
        notifications_bp,
        auth_bp,
        users_bp,
        profiles_bp,
        room_management_bp,
        device_management_bp,
        device_monitoring_bp,
        occupancy_bp,
        assistance_bp,
        gateway_bp,
        emergency_broadcast_bp,
        emergency_broadcast_api_bp,
        emergency_broadcast_gateway_bp,
        em1_gateway_bp,
        em1_admin_bp,
        roles_bp,
    ):
        app.register_blueprint(blueprint)
    register_request_logging(app)
