import os
import time
from datetime import UTC, datetime

import requests
import serial
from dotenv import load_dotenv

load_dotenv()

# Configuration
SERIAL_PORT = os.getenv("GATEWAY_SERIAL_PORT", "COM5")
BAUD_RATE = int(os.getenv("GATEWAY_BAUD_RATE", "9600"))

BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:5000").rstrip("/")
GATEWAY_ID = os.getenv("GATEWAY_ID", "GW-1")

GATEWAY_API_KEY = os.getenv("GATEWAY_API_KEY")


def send_event(path, payload):
    if not GATEWAY_API_KEY:
        raise RuntimeError("GATEWAY_API_KEY must be configured")
    headers = {"X-Gateway-Key": GATEWAY_API_KEY}
    try:
        response = requests.post(
            f"{BACKEND_URL}{path}", json=payload, headers=headers, timeout=5
        )
        response.raise_for_status()
        print("Gateway event recorded:", response.status_code)
    except requests.RequestException as error:
        print("API request failed:", error)


def send_assistance(device_id):
    send_event("/api/assistance/requests", {"device_id": device_id})


def process_message(message):
    if not message.startswith("RX|"):
        return

    data = message[3:].split(",")

    if len(data) == 2 and data[0] == "ASSISTANCE" and data[1]:
        send_assistance(data[1])
    elif len(data) == 4 and data[0] == "OCCUPANCY" and all(data[1:]):
        _, device_id, event_type, occupancy_status = data
        send_event(
            "/api/gateway/messages",
            {
                "gateway_id": GATEWAY_ID,
                "device_id": device_id,
                "event_type": event_type,
                "occupancy_status": occupancy_status,
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )
    else:
        print("Invalid message format")


def main():
    if not GATEWAY_API_KEY:
        raise RuntimeError("GATEWAY_API_KEY must be configured")
    gateway = serial.Serial(port=SERIAL_PORT, baudrate=BAUD_RATE, timeout=1)
    try:
        time.sleep(2)
        print("Gateway connected! Listening for incoming events...")
        while True:
            if gateway.in_waiting > 0:
                message = gateway.readline().decode("utf-8", errors="replace").strip()
                print("Received:", message)
                process_message(message)
            else:
                time.sleep(0.01)
    except KeyboardInterrupt:
        print("Gateway Bridge stopped")
    finally:
        gateway.close()


if __name__ == "__main__":
    main()
