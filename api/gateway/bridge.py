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

BASE_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:5000").rstrip("/")

ASSISTANCE_API_URL = f"{BASE_URL}/assistance-requests"
OCCUPANCY_API_URL = f"{BASE_URL}/api/occupancy/events"

DEVICES = {
    "101": {
        "room_id": 1,
        "device_id": "DEV001",
        "device_key": os.getenv("DEVICE_KEY_101")
    },
    "102": {
        "room_id": 2,
        "device_id": "DEV002",
        "device_key": os.getenv("DEVICE_KEY_102")
    }
}

# Track successfully submitted statuses per room
last_assistance_status = {}
last_occupancy_status = {}


# =====================================
# SEND ASSISTANCE REQUEST
# =====================================

def send_assistance(room_id, device_id, device_key):

    if not device_key:
        print(f"No device credential is configured for {device_id}")
        return False

    payload = {
        "room_id": room_id,
        "device_id": device_id
    }

    headers = {
        "X-Device-Key": device_key
    }

    try:
        response = requests.post(
            ASSISTANCE_API_URL,
            json=payload,
            headers=headers,
            timeout=5
        )

        response.raise_for_status()

        print(f"Assistance recorded: {device_id}")
        print(f"HTTP Status: {response.status_code}")

        return True

    except requests.RequestException as error:
        print(f"Assistance API failed: {error}")

        if error.response is not None:
            print(error.response.text)

        return False


# =====================================
# SEND OCCUPANCY EVENT
# =====================================

def send_occupancy(room_id, device_id, occupancy, device_key):

    if not device_key:
        print(f"No device credential is configured for {device_id}")
        return False

    payload = {
        "room_id": room_id,
        "device_id": device_id,
        "event_type": "STATUS_REPORTED",
        "occupancy_status": occupancy
    }

    headers = {"X-Device-Key": device_key}

    try:
        response = requests.post(
            OCCUPANCY_API_URL,
            json=payload,
            headers=headers,
            timeout=5
        )

        response.raise_for_status()

        print(f"Occupancy recorded: {device_id}")
        print(f"New status: {occupancy}")
        print(f"HTTP Status: {response.status_code}")

        return True

    except requests.RequestException as error:
        print(f"Occupancy API failed: {error}")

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

    # =================================
    # PROCESS OCCUPANCY
    # =================================

    previous_occupancy = last_occupancy_status.get(
        room_number
    )

    if previous_occupancy != occupancy:

        success = send_occupancy(
            room_id,
            device_id,
            occupancy,
            device_key,
        )

        if success:
            last_occupancy_status[room_number] = occupancy

    else:
        print("Occupancy unchanged. Skipping API request.")

    # =================================
    # PROCESS ASSISTANCE
    # =================================

    previous_assistance = last_assistance_status.get(
        room_number, "NONE"
    )

    if assistance == "REQUESTED":

        if previous_assistance != "REQUESTED":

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
