"""External key lookup contract. Raw radio keys never enter the database."""

from typing import Protocol

from .authentication import AuthenticationError


class RadioKeyProvider(Protocol):
    def get_key(self, device_id: str, key_id: int) -> bytes | None:
        """Return that device/version's 32-byte key, including retained history."""


def load_radio_key(provider: RadioKeyProvider, device_id: str, key_id: int) -> bytes:
    if not isinstance(device_id, str) or not device_id:
        raise AuthenticationError("Device identity is required")
    key = provider.get_key(device_id, key_id)
    if key is None:
        raise AuthenticationError("No radio key for device and version")
    if not isinstance(key, bytes) or len(key) != 32:
        raise AuthenticationError("Invalid radio key material")
    return key
