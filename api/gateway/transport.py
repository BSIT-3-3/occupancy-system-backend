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

    def readline(self) -> bytes:
        return self._serial.read_until(b"\n", 162)

    def write(self, data: bytes) -> int:
        return self._serial.write(data)

    def close(self) -> None:
        self._serial.close()
