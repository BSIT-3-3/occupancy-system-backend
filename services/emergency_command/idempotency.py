"""Canonical request identity and durable publication result lookup."""

import hashlib
import json

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import EmergencyOperation
from services.errors import ConflictError, InvalidReferenceError


def validate_idempotency_key(key: str) -> str:
    if not isinstance(key, str) or not key.strip() or len(key) > 100:
        raise InvalidReferenceError("A nonempty idempotency key of at most 100 characters is required")
    return key


def publication_fingerprint(message_text: str, room_ids: tuple[int, ...], original_id=None) -> str:
    fields = {"message_text": message_text, "target_room_ids": room_ids}
    if original_id is not None:
        fields["supersedes_broadcast_id"] = original_id
    canonical = json.dumps(
        fields,
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


def existing_publication(actor_id: int, key: str, fingerprint: str):
    operation = db.session.execute(
        select(EmergencyOperation).where(
            EmergencyOperation.scope == "PUBLISH",
            EmergencyOperation.actor_id == actor_id,
            EmergencyOperation.idempotency_key == key,
        )
    ).scalar_one_or_none()
    if operation is None:
        return None
    if operation.request_fingerprint != fingerprint or operation.broadcast_id is None:
        raise ConflictError("Idempotency key was used for a different publication")
    return operation.broadcast_id
