import json
import logging
import math
import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask
from flask_cors import CORS
from sqlalchemy import URL

from database.extensions import db, jwt, limiter, migrate, socketio
from database.models import device_provisioning  # noqa: F401 -- register migration metadata


def create_app(config_override=None):
    load_dotenv(override=True)

    app = Flask(__name__)

    database_url = URL.create(
        drivername="postgresql+psycopg",
        username=os.getenv("DB_USER", "").strip(),
        password=os.getenv("DB_PASSWORD", ""),
        host=os.getenv("DB_HOST", "").strip(),
        port=int(os.getenv("DB_PORT", "5432").strip()),
        database=os.getenv("DB_NAME", "").strip(),
    )

    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY")
    try:
        device_key_hashes = json.loads(os.getenv("DEVICE_API_KEY_HASHES", "{}"))
    except json.JSONDecodeError as error:
        raise RuntimeError("DEVICE_API_KEY_HASHES must be a JSON object keyed by device ID") from error
    if not isinstance(device_key_hashes, dict) or any(
        not isinstance(device_id, str) or not device_id.strip()
        or not isinstance(key_hash, str) or len(key_hash) != 64
        or any(character not in "0123456789abcdefABCDEF" for character in key_hash)
        for device_id, key_hash in device_key_hashes.items()
    ):
        raise RuntimeError("DEVICE_API_KEY_HASHES must map device IDs to SHA-256 hex digests")
    app.config["DEVICE_API_KEY_HASHES"] = {
        device_id: key_hash.lower() for device_id, key_hash in device_key_hashes.items()
    }
    # Explicit gates: the existing development database is not migrated yet.
    app.config["DEVICE_PROVISIONING_API_ENABLED"] = (
        os.getenv("DEVICE_PROVISIONING_API_ENABLED", "0") == "1"
    )
    app.config["DEVICE_DYNAMIC_CREDENTIALS_ENABLED"] = (
        os.getenv("DEVICE_DYNAMIC_CREDENTIALS_ENABLED", "0") == "1"
    )
    app.config["DEVICE_PROVISIONING_SECRET_DIR"] = os.getenv(
        "DEVICE_PROVISIONING_SECRET_DIR", ""
    )
    app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"] = os.getenv(
        "PHYSICAL_GATEWAY_MANIFEST_DIR",
        str(Path(__file__).resolve().parent.parent / ".simulator")
    )
    app.config["EM1_PHYSICAL_TEST_PREP_ENABLED"] = (
        os.getenv("EM1_PHYSICAL_TEST_PREP_ENABLED", "0") == "1"
    )
    app.config["EM1_REMOTE_USB_PROVISIONING_ENABLED"] = (
        os.getenv("EM1_REMOTE_USB_PROVISIONING_ENABLED", "0") == "1"
    )
    app.config["EM1_PHYSICAL_TEST_TRANSMIT_ENABLED"] = (
        os.getenv("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED", "0") == "1"
    )
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(minutes=15)
    app.config["JWT_REFRESH_TOKEN_EXPIRES"] = timedelta(days=7)
    app.config["AUTH_SESSION_MAX_AGE"] = timedelta(days=30)
    try:
        heartbeat_timeout_seconds = int(
            os.getenv("DEVICE_HEARTBEAT_TIMEOUT_SECONDS", "120")
        )
    except ValueError as error:
        raise RuntimeError(
            "DEVICE_HEARTBEAT_TIMEOUT_SECONDS must be a positive integer"
        ) from error
    if heartbeat_timeout_seconds <= 0:
        raise RuntimeError("DEVICE_HEARTBEAT_TIMEOUT_SECONDS must be a positive integer")
    app.config["DEVICE_HEARTBEAT_TIMEOUT_SECONDS"] = heartbeat_timeout_seconds
    try:
        reconciliation_interval = float(
            os.getenv("DEVICE_RECONCILIATION_INTERVAL_SECONDS", "30")
        )
    except ValueError as error:
        raise RuntimeError(
            "DEVICE_RECONCILIATION_INTERVAL_SECONDS must be a positive number"
        ) from error
    app.config["DEVICE_RECONCILIATION_INTERVAL_SECONDS"] = reconciliation_interval
    app.config["RATELIMIT_STORAGE_URI"] = os.getenv(
        "RATE_LIMIT_STORAGE_URI", "memory://"
    )
    app.config["RATELIMIT_ENABLED"] = (
        os.getenv("RATELIMIT_ENABLED", "true").strip().lower() == "true"
    )
    app.config["RATELIMIT_HEADERS_ENABLED"] = True
    try:
        max_content_length = int(os.getenv("MAX_CONTENT_LENGTH", "2097152"))
    except ValueError as error:
        raise RuntimeError(
            "MAX_CONTENT_LENGTH must be a positive integer"
        ) from error
    if max_content_length <= 0:
        raise RuntimeError("MAX_CONTENT_LENGTH must be a positive integer")
    app.config["MAX_CONTENT_LENGTH"] = max_content_length
    app.config["JWT_TOKEN_LOCATION"] = ["headers"]
    app.config["JWT_ALGORITHM"] = "HS256"
    app.config["JWT_DECODE_ALGORITHMS"] = ["HS256"]

    if config_override:
        app.config.update(config_override)

    try:
        reconciliation_interval = float(
            app.config["DEVICE_RECONCILIATION_INTERVAL_SECONDS"]
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError(
            "DEVICE_RECONCILIATION_INTERVAL_SECONDS must be a positive number"
        ) from error
    if not math.isfinite(reconciliation_interval) or reconciliation_interval <= 0:
        raise RuntimeError(
            "DEVICE_RECONCILIATION_INTERVAL_SECONDS must be a positive number"
        )
    app.config["DEVICE_RECONCILIATION_INTERVAL_SECONDS"] = reconciliation_interval

    socket_origins = app.config.get(
        "SOCKETIO_ALLOWED_ORIGINS",
        os.getenv("SOCKETIO_ALLOWED_ORIGINS", ""),
    )
    if isinstance(socket_origins, str):
        socket_origins = [
            origin.strip()
            for origin in socket_origins.split(",")
            if origin.strip()
        ]
    if not isinstance(socket_origins, (list, tuple)) or any(
        not isinstance(origin, str) or not origin.strip() or origin.strip() == "*"
        for origin in socket_origins
    ):
        raise RuntimeError(
            "SOCKETIO_ALLOWED_ORIGINS must contain exact origins; "
            "wildcard is not allowed"
        )
    app.config["SOCKETIO_ALLOWED_ORIGINS"] = tuple(origin.strip() for origin in socket_origins)
    try:
        auth_check_interval = float(app.config.get("SOCKETIO_AUTH_CHECK_INTERVAL", 15))
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            "SOCKETIO_AUTH_CHECK_INTERVAL must be a positive number"
        ) from error
    if auth_check_interval <= 0:
        raise RuntimeError(
            "SOCKETIO_AUTH_CHECK_INTERVAL must be a positive number"
        )
    app.config["SOCKETIO_AUTH_CHECK_INTERVAL"] = auth_check_interval
    app.config["REALTIME_DIAGNOSTICS"] = (
        os.getenv("REALTIME_DIAGNOSTICS", "false").strip().lower() == "true"
    )
    if app.config["REALTIME_DIAGNOSTICS"]:
        app.logger.setLevel(logging.INFO)
        logging.getLogger("realtime").setLevel(logging.INFO)

    jwt_secret = app.config.get("JWT_SECRET_KEY")
    if not isinstance(jwt_secret, str) or len(jwt_secret) < 32:
        raise RuntimeError(
            "JWT_SECRET_KEY must be configured with at least 32 characters"
        )

    db.init_app(app)
    migrate.init_app(app, db)
    jwt.init_app(app)
    limiter.init_app(app)
    # Import handlers before init_app so Flask-SocketIO binds them to each app's
    # underlying server during initialization.
    import realtime.handlers  # noqa: F401

    socketio.init_app(
        app,
        async_mode="threading",
        cors_allowed_origins=list(app.config["SOCKETIO_ALLOWED_ORIGINS"]) or None,
        manage_session=False,
    )   

    from api.responses import error_response

    @app.errorhandler(413)
    def _payload_too_large(error):
        return error_response("Request payload too large", 413)

    @app.errorhandler(429)
    def _rate_limit_exceeded(error):
        return error_response("Too many requests. Please try again later.", 429)

    allowed_origins = [
        origin.strip()
        for origin in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    ]

    if allowed_origins:
        CORS(
            app,
            origins=allowed_origins,
            allow_headers=[
                "Content-Type",
                "Authorization",
                "X-Device-Key",
                "Idempotency-Key",
            ],
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        )


    return app
