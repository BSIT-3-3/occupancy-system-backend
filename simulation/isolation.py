"""Fail-closed ownership checks for the networked desktop simulator."""

import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import URL, create_engine, text

_COMMENT_PREFIX = "EM1_DESKTOP_SIMULATOR_OWNER:"
_NAME = re.compile(r"em1_sim_[a-z0-9_]{1,48}\Z")


def _database_url():
    if os.getenv("EM1_SIM_POSTGRES_ISOLATED") != "1" or os.getenv("EM1_SIM_POSTGRES_URL"):
        raise ValueError("Desktop simulation requires explicit isolated database mode")
    values = dotenv_values(".env")
    name = os.getenv("EM1_SIM_POSTGRES_DB", "")
    host = (values.get("DB_HOST") or "").strip().lower()
    if (not _NAME.fullmatch(name) or name == values.get("DB_NAME")
            or host not in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("Desktop simulation requires a separate local em1_sim_ database")
    try:
        port = int(values.get("DB_PORT") or "5432")
    except ValueError as error:
        raise ValueError("Invalid local PostgreSQL port") from error
    return URL.create("postgresql+psycopg", username=values.get("DB_USER"),
                      password=values.get("DB_PASSWORD"), host=host,
                      port=port, database=name)


def _database_identity(connection):
    return connection.execute(text(
        "SELECT current_user, pg_get_userbyid(datdba), "
        "shobj_description(oid, 'pg_database') "
        "FROM pg_database WHERE datname = current_database()"
    )).one()


def _provisioning():
    return [{"id": f"EM-SIM-{index}", "address": index,
             "radio": secrets.token_hex(32), "http": secrets.token_hex(32)}
            for index in range(1, 6)]


def _read_config(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(config, list) or len(config) != 5
            or any(not isinstance(item, dict) or set(item) != {"id", "address", "radio", "http"}
                   or item["id"] != f"EM-SIM-{index}"
                   or item["address"] != index
                   or any(not isinstance(item[key], str)
                          or not re.fullmatch(r"[0-9a-f]{64}", item[key])
                          for key in ("radio", "http"))
                   for index, item in enumerate(config, 1))):
        raise ValueError("Simulator provisioning file is invalid")
    return config


def verify_desktop_isolation(storage, *, initialize=False):
    """Return (database URL, five dummy identities) only for a paired owner marker.

    First use requires an empty, locally owned PostgreSQL database and empty
    storage directory. A database comment and storage marker share a random
    owner nonce; later launches must match both and the provisioning digest.
    """
    url = _database_url()
    root = Path(storage).resolve()
    marker_path = root / "desktop-owner.json"
    config_path = root / "dummy-provisioning.json"
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            current_user, owner, comment = _database_identity(connection)
            if current_user != owner:
                raise ValueError("Simulator database must be owned by its local test role")
            if initialize:
                if root.exists() and any(root.iterdir()):
                    raise ValueError("First desktop simulator startup requires empty storage")
                if comment is not None:
                    raise ValueError("Simulator database already has an ownership comment")
                existing_objects = connection.scalar(text(
                    "SELECT (SELECT count(*) FROM pg_namespace "
                    "WHERE nspname NOT IN ('public', 'information_schema') "
                    "AND nspname NOT LIKE 'pg_%') + "
                    "(SELECT count(*) FROM pg_class c JOIN pg_namespace n "
                    "ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
                    "AND c.relkind IN ('r','p','v','m','f','S'))"
                ))
                if existing_objects:
                    raise ValueError("First desktop simulator startup requires an empty database")
                nonce = secrets.token_hex(24)
                config = _provisioning()
                root.mkdir(parents=True, exist_ok=True)
                config_bytes = json.dumps(config, sort_keys=True).encode("utf-8")
                marker = {"version": 1, "database": url.database, "host": url.host,
                          "port": url.port, "owner_nonce": nonce,
                          "provisioning_sha256": hashlib.sha256(config_bytes).hexdigest()}
                try:
                    with config_path.open("xb") as stream:
                        stream.write(config_bytes)
                    with marker_path.open("x", encoding="utf-8") as stream:
                        json.dump(marker, stream, sort_keys=True)
                    # Name and nonce are restricted to safe ASCII before SQL construction.
                    connection.execute(text(f'COMMENT ON DATABASE "{url.database}" IS '
                                            f"'{_COMMENT_PREFIX}{nonce}'"))
                    connection.commit()
                except Exception:
                    connection.rollback()
                    marker_path.unlink(missing_ok=True)
                    config_path.unlink(missing_ok=True)
                    raise
                return url, config
            if not marker_path.is_file() or not config_path.is_file():
                raise ValueError("Simulator database and storage have no matching ownership marker")
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            if (not isinstance(marker, dict) or marker.get("version") != 1
                    or marker.get("database") != url.database
                    or marker.get("host") != url.host or marker.get("port") != url.port
                    or not isinstance(marker.get("owner_nonce"), str)
                    or not re.fullmatch(r"[0-9a-f]{48}", marker["owner_nonce"])
                    or comment != _COMMENT_PREFIX + marker["owner_nonce"]
                    or hashlib.sha256(config_path.read_bytes()).hexdigest()
                    != marker.get("provisioning_sha256")):
                raise ValueError("Simulator database ownership and storage do not match")
            return url, _read_config(config_path)
    finally:
        engine.dispose()
