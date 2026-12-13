"""A serial timeout must not turn one Gateway report into two messages."""

from api.gateway.transport import SerialDuplexTransport


class Port:
    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def read_until(self, _separator, _size):
        return next(self.chunks)


def test_timeout_preserves_partial_status():
    transport = object.__new__(SerialDuplexTransport)
    transport._serial = Port([b"RX|STATUS|201|OCC", b"", b"UPIED|NONE|0\n"])
    transport._pending = bytearray()
    transport._discarding = False
    assert transport.readline() == b""
    assert transport.readline() == b"RX|STATUS|201|OCCUPIED|NONE|0\n"


def test_overlong_line_is_discarded_through_newline():
    transport = object.__new__(SerialDuplexTransport)
    transport._serial = Port([b"X" * 162, b"Y" * 8 + b"\n",
                              b"RX|STATUS|201|AVAILABLE|NONE|0\n"])
    transport._pending = bytearray()
    transport._discarding = False
    assert transport.readline() == b"RX|STATUS|201|AVAILABLE|NONE|0\n"
