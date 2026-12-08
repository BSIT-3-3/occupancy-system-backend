import os
import time
import serial
import requests

from dotenv import load_dotenv

load_dotenv()

# =====================================
# CONFIGURATION
# =====================================

SERIAL_PORT = os.getenv("SERIAL_PORT", "COM5")
BAUD_RATE = int(os.getenv("BAUD_RATE", "9600"))

API_URL = "http://127.0.0.1:5000/assistance-requests"

# Room number to registered device mapping
DEVICES = {
    "101": {
        "room_id": 1,
        "device_id": "DEV001",
        "device_key": os.environ["DEVICE_KEY_101"]
    },
    "102": {
        "room_id": 2,
        "device_id": "DEV002",
        "device_key": os.environ["DEVICE_KEY_102"]
    }
}

# Track assistance status separately per room
last_assistance_status = {}

# =====================================
# SEND ASSISTANCE REQUEST
# =====================================

def send_assistance(room_id, device_id, device_key):
    payload = {
        "room_id": room_id,
        "device_id": device_id
    }

    headers = {
        "X-Device-Key": device_key
    }

    try:
        response = requests.post(
            API_URL,
            json=payload,
            headers=headers,
            timeout=5
        )

        response.raise_for_status()

        print(f"Assistance recorded: {device_id}")
        print(f"HTTP Status: {response.status_code}")

        return True

    except requests.RequestException as error:
        print(f"API request failed for {device_id}: {error}")

        if error.response is not None:
            print(error.response.text)

        return False


# =====================================
# PROCESS LORA MESSAGE
# =====================================

def process_message(message):

    if not message.startswith("RX|"):
        return

    parts = message.split("|")

    if len(parts) != 6:
        print("Invalid message format")
        return

    prefix, event_type, room_number, occupancy, assistance, emergency = parts

    if event_type != "STATUS":
        return

    if (
        occupancy not in ("OCCUPIED", "AVAILABLE")
        or assistance not in ("REQUESTED", "NONE")
        or emergency not in ("0", "1")
    ):
        print("Invalid status values")
        return

    device = DEVICES.get(room_number)

    if device is None:
        print(f"Unknown room: {room_number}")
        return

    room_id = device["room_id"]
    device_id = device["device_id"]
    device_key = device["device_key"]

    print("------------------------------")
    print(f"Room: {room_number}")
    print(f"Device: {device_id}")
    print(f"Occupancy: {occupancy}")
    print(f"Assistance: {assistance}")
    print(f"Emergency: {emergency}")
    print("------------------------------")

    previous_status = last_assistance_status.get(
        room_number, "NONE"
    )

    # Send only when assistance changes to REQUESTED
    if assistance == "REQUESTED":

        if previous_status != "REQUESTED":

            success = send_assistance(
                room_id,
                device_id,
                device_key
            )

            if success:
                last_assistance_status[room_number] = "REQUESTED"

        else:
            print("Assistance already submitted")

    elif assistance == "NONE":
        last_assistance_status[room_number] = "NONE"


# =====================================
# MAIN GATEWAY LOOP
# =====================================

def main():

    print(f"Connecting to Gateway on {SERIAL_PORT}...")

    try:
        with serial.Serial(
            port=SERIAL_PORT,
            baudrate=BAUD_RATE,
            timeout=1
        ) as gateway:

            time.sleep(2)

            print("Gateway connected!")
            print("Listening for incoming events...")

            while True:

                if gateway.in_waiting > 0:

                    message = gateway.readline().decode(
                        "utf-8",
                        errors="replace"
                    ).strip()

                    if message:
                        print("Received:", message)
                        process_message(message)

                else:
                    time.sleep(0.01)

    except serial.SerialException as error:
        print("Serial connection failed:", error)

    except KeyboardInterrupt:
        print("Gateway Bridge stopped")


if __name__ == "__main__":
    main()