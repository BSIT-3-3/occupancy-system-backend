"""Gateway presence reports retain changes and security evidence without poll logs."""

import time

from database.extensions import db
from database.models.activity_log import ActivityLog
from services.device import physical_onboarding

_PATH = "/devices/physical-gateway/presence"


def _enable(app, monkeypatch):
    app.config.update(DEVICE_PROVISIONING_API_ENABLED=True,
                      EM1_PHYSICAL_TEST_PREP_ENABLED=True)
    monkeypatch.setattr(
        "api.device_management.physical_onboarding_routes._database_identity",
        lambda: {"database": "isolated"},
    )


def _presence_logs(app):
    with app.app_context():
        return [(row.event_type, row.actor_id, row.details)
                for row in db.session.query(ActivityLog).filter(
                    ActivityLog.resource_type == "physical_gateway"
                ).order_by(ActivityLog.log_id)]


def test_repeated_unchanged_presence_does_not_append_audit_rows(
        app, client, monkeypatch):
    _enable(app, monkeypatch)
    for ids in (["NODE-B", "NODE-A"], ["NODE-A", "NODE-B"],
                ["NODE-A", "NODE-B"]):
        response = client.post(_PATH, json={"device_ids": ids})
        assert response.status_code == 200
        assert response.json == {"accepted": True}

    logs = _presence_logs(app)
    assert len(logs) == 1
    with app.app_context():
        assert db.session.query(ActivityLog).count() == 1
    assert logs[0][0] == "GATEWAY_PRESENCE_STARTED"
    assert logs[0][1] == str(app.config["TEST_ADMIN_ID"])
    assert logs[0][2] == {"device_count": 2,
                          "added_device_ids": ["NODE-A", "NODE-B"],
                          "removed_device_ids": []}
    with app.app_context():
        assert app.extensions["physical_gateway_presence"]["devices"] == {
            "NODE-A", "NODE-B"}


def test_presence_change_and_return_after_gap_are_audited(
        app, client, monkeypatch):
    _enable(app, monkeypatch)
    assert client.post(_PATH, json={"device_ids": ["NODE-A"]}).status_code == 200
    assert client.post(_PATH, json={"device_ids": ["NODE-A", "NODE-B"]}).status_code == 200
    assert client.post(_PATH, json={"device_ids": ["NODE-B"]}).status_code == 200
    assert client.post(_PATH, json={"device_ids": ["NODE-B"]}).status_code == 200
    with app.app_context():
        app.extensions["physical_gateway_presence"]["at"] = time.monotonic() - 21
    assert client.post(_PATH, json={"device_ids": ["NODE-B"]}).status_code == 200

    logs = _presence_logs(app)
    with app.app_context():
        assert db.session.query(ActivityLog).count() == 4
    assert [row[0] for row in logs] == [
        "GATEWAY_PRESENCE_STARTED", "GATEWAY_ROUTING_CHANGED",
        "GATEWAY_ROUTING_CHANGED", "GATEWAY_PRESENCE_RESTORED"]
    assert logs[1][2]["added_device_ids"] == ["NODE-B"]
    assert logs[2][2]["removed_device_ids"] == ["NODE-A"]
    assert logs[3][2]["added_device_ids"] == []


def test_rejected_presence_requests_remain_auditable(
        app, client, unauthenticated_client, monkeypatch):
    _enable(app, monkeypatch)
    assert unauthenticated_client.post(_PATH, json={"device_ids": []}).status_code == 401
    assert client.post(_PATH, json={"device_ids": []}, environ_overrides={
        "REMOTE_ADDR": "192.0.2.8"}).status_code == 403
    assert client.post(_PATH, json={"device_ids": ["NODE-A", "NODE-A"]}).status_code == 400
    assert [row[0] for row in _presence_logs(app)] == [
        "GATEWAY_PRESENCE_REJECTED"] * 3
    with app.app_context():
        assert db.session.query(ActivityLog).count() == 3
    assert "physical_gateway_presence" not in app.extensions


def test_other_device_management_mutations_keep_request_audit(
        app, client, monkeypatch):
    _enable(app, monkeypatch)
    monkeypatch.setattr(physical_onboarding, "install",
                        lambda device_id, port, *, actor_id: {
                            "device_id": device_id, "radio_verified": True})
    response = client.post("/devices/NODE-A/physical-usb-install",
                           json={"port": "COM20"})
    assert response.status_code == 200
    with app.app_context():
        logs = db.session.query(ActivityLog).filter_by(
            event_type="PHYSICAL_USB_INSTALL").all()
        assert len(logs) == 1
        assert logs[0].actor_id == str(app.config["TEST_ADMIN_ID"])
