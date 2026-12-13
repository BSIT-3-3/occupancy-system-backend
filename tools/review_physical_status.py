"""Read-only non-secret physical integration evidence."""
from sqlalchemy import text

from database import create_app
from database.extensions import db

app = create_app()
with app.app_context():
    db.session.execute(text("SET TRANSACTION READ ONLY"))
    for query in (
        "SELECT d.device_id, r.room_number, r.is_active, d.registration_status, d.current_status, d.radio_address, d.radio_key_id FROM room_device d JOIN room r ON r.room_id=d.room_id",
        "SELECT broadcast_id, schedule_state FROM emergency_broadcast",
        "SELECT broadcast_id, reservation_state, count(*) FROM emergency_broadcast_target GROUP BY broadcast_id, reservation_state",
        "SELECT device_id, stage, device_kind FROM device_enrollment",
        "SELECT device_id, status, count(*) FROM assistance_request GROUP BY device_id, status",
    ):
        print([dict(row) for row in db.session.execute(text(query)).mappings()])
    db.session.rollback()
