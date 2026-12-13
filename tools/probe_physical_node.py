"""Read the Room Node's non-secret USB identity reply without changing state."""

import argparse
import time

import serial


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--wait", type=float, default=3)
    args = parser.parse_args()
    with serial.Serial(args.port, 9600, timeout=4, write_timeout=3) as node:
        time.sleep(args.wait)
        node.reset_input_buffer()
        node.write(b"EM1Q")
        print(repr(node.readline()[:120]))


if __name__ == "__main__":
    main()
