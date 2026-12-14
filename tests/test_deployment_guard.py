from sqlalchemy import create_engine, text

from tools.deployment_guard import snapshot


def test_shutdown_guard_detects_unresolved_reservation_and_in_flight_command():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num TEXT)"))
        connection.execute(text("CREATE TABLE emergency_broadcast_target (reservation_state TEXT)"))
        connection.execute(text("CREATE TABLE emergency_command (transmission_state TEXT)"))
        connection.execute(text("INSERT INTO alembic_version VALUES ('c9d5e7f1a203')"))
        connection.execute(text("INSERT INTO emergency_broadcast_target VALUES ('UNRESOLVED')"))
        connection.execute(text("INSERT INTO emergency_command VALUES ('PERMITTED')"))
        assert snapshot(connection) == ("c9d5e7f1a203", 1, 1)
        connection.execute(text("UPDATE emergency_broadcast_target SET reservation_state='RELEASED'"))
        connection.execute(text("UPDATE emergency_command SET transmission_state='ACK_STOPPED'"))
        assert snapshot(connection) == ("c9d5e7f1a203", 0, 0)
