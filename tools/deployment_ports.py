"""List local serial ports without credentials or device configuration."""

import json

from serial.tools.list_ports import comports


def main():
    print(json.dumps([
        {"port": port.device, "description": port.description,
         "gateway_candidate": (port.vid, port.pid) == (0x1A86, 0x7523)}
        for port in comports()
    ]))


if __name__ == "__main__":
    main()
