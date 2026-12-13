import os
import time

import requests
import serial
from dotenv import load_dotenv

from api.gateway.em1_bridge import EmergencyBridge
from api.gateway.transport import SerialDuplexTransport

load_dotenv()

# =====================================
# CONFIGURATION
# =====================================

SERIAL_PORT = os.getenv("SERIAL_PORT") or os.getenv("GATEWAY_SERIAL_PORT")
BAUD_RATE = int(os.getenv("BAUD_RATE") or os.getenv("GATEWAY_BAUD_RATE") or "9600")

BASE_URL = (os.getenv("BACKEND_URL") or os.getenv("BACKEND_API_URL") or "").rstrip("/")

ASSISTANCE_API_URL = f"{BASE_URL}/assistance-requests"
OCCUPANCY_API_URL = f"{BASE_URL}/api/occupancy/events"
HEARTBEAT_API_URL = f"{BASE_URL}/api/gateway/devices"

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
# SEND DEVICE HEARTBEAT
# =====================================

def send_heartbeat(device_id, device_key):
    """Record communication from one mapped device through its own credential."""
    if not device_key:
        print(f"No device credential is configured for {device_id}")
        return False

    endpoint = f"{HEARTBEAT_API_URL}/{device_id}/heartbeat"
    headers = {"X-Device-Key": device_key}
    try:
        response = requests.post(endpoint, headers=headers, timeout=5)
        response.raise_for_status()
        print(f"Heartbeat recorded: {device_id}")
        return True
    except requests.RequestException as error:
        status = error.response.status_code if error.response is not None else "unavailable"
        print(f"Heartbeat request failed for {device_id}: HTTP {status}")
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

    _prefix, event_type, room_number, occupancy, assistance, emergency = parts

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

    # Every valid packet confirms device connectivity, even when its reported
    # occupancy and assistance states have not changed.
    send_heartbeat(device_id, device_key)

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
    if not SERIAL_PORT or not BASE_URL:
        print("SERIAL_PORT and BACKEND_URL are required for legacy Bridge startup")
        return
    print(f"Connecting to Gateway on {SERIAL_PORT}...")
    try:
        while True:
            runtime = None
            try:
                transport = SerialDuplexTransport(port=SERIAL_PORT, baudrate=BAUD_RATE)
                # The physical adapter is deliberately legacy-only in this phase.
                runtime = EmergencyBridge(transport=transport, devices=[], api=None,
                                          status_handler=process_message)
                runtime.start()
                print("Gateway connected; listening for upstream status events")
                while not runtime.stop_event.wait(0.2):
                    pass
            except serial.SerialException:
                print("Serial connection unavailable; reconnecting")
            finally:
                if runtime is not None:
                    runtime.stop()
            time.sleep(2)
    except serial.SerialException as error:
        print("Serial connection failed:", error)
    except KeyboardInterrupt:
        print("Gateway Bridge stopped")


if __name__ == "__main__":
    main()
