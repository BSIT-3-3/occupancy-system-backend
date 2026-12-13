"""Duplex line transport for the Bridge; physical EM1 requires explicit gates."""

from typing import Protocol

import serial


class DuplexTransport(Protocol):
    def readline(self) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def close(self) -> None: ...


class SerialDuplexTransport:
    """Serial adapter; EM1 Bridge rejects it unless test authorization is explicit."""

    def __init__(self, *, port: str, baudrate: int, timeout: float = 1):
        self._serial = serial.Serial(port=port, baudrate=baudrate, timeout=timeout)
        self._pending = bytearray()
        self._discarding = False

    def readline(self) -> bytes:
        # A serial timeout is not a frame boundary. Preserve fragments until
        # newline; discard an overlong line without leaking its contents.
        while True:
            chunk = self._serial.read_until(b"\n", 162)
            if not chunk:
                return b""
            if self._discarding:
                if b"\n" in chunk:
                    self._discarding = False
                continue
            self._pending.extend(chunk)
            if len(self._pending) > 162:
                self._pending.clear()
                self._discarding = b"\n" not in chunk
                continue
            if self._pending.endswith(b"\n"):
                result = bytes(self._pending)
                self._pending.clear()
                return result

    def write(self, data: bytes) -> int:
        return self._serial.write(data)

    def close(self) -> None:
        self._serial.close()
