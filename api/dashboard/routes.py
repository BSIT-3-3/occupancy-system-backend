from flask import Blueprint
from sqlalchemy.exc import SQLAlchemyError

from api.responses import database_error_response, success_response
from api.security import admin_required
from database.extensions import limiter
from services.dashboard.summary import get_dashboard_summary
from services.security.rate_limits import READ

dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/api/dashboard")


@dashboard_bp.get("/summary")
@limiter.limit(READ)
@admin_required
def dashboard_summary():
    """Return current room, assistance, emergency delivery, and device status.
    ---
    tags:
      - Dashboard
    security:
      - Bearer: []
    responses:
      200:
        description: Current dashboard snapshot
      401:
        description: Authentication required
      403:
        description: Administrator access required
      500:
        description: Dashboard data could not be loaded
    """
    try:
        return success_response(get_dashboard_summary())
    except SQLAlchemyError as error:
        return database_error_response("dashboard.summary", error)
