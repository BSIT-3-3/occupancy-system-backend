
import os
import time
import serial
import requests

# Configuration
SERIAL_PORT = "COM5"
BAUD_RATE = 9600

API_URL = "http://127.0.0.1:5000/api/assistance/requests"

DEVICE_KEY = os.environ["DEVICE_KEY"]

# Connect to Arduino Gateway
gateway = serial.Serial(
    port=SERIAL_PORT,
    baudrate=BAUD_RATE,
    timeout=1
)

# Wait for Arduino initialization
time.sleep(2)

print("Gateway connected!")
print("Listening for incoming events...")


def send_assistance(device_id):
    payload = {
        "device_id": device_id
    }

    headers = {
        "X-Device-Key": DEVICE_KEY
    }

    try:
        response = requests.post(
            API_URL,
            json=payload,
            headers=headers,
            timeout=5
        )

        response.raise_for_status()

        print("Assistance successfully recorded")
        print(response.status_code)
        print(response.text)

    except requests.RequestException as error:
        print("API request failed:", error)


def process_message(message):
    if not message.startswith("RX|"):
        return

    data = message[3:].split(",")

    if len(data) != 2:
        print("Invalid message format")
        return

    event_type, device_id = data

    if event_type == "ASSISTANCE" and device_id:
        send_assistance(device_id)


try:
    while True:
        if gateway.in_waiting > 0:
            message = gateway.readline().decode(
                "utf-8",
                errors="replace"
            ).strip()

            print("Received:", message)

            process_message(message)
        else:
            time.sleep(0.01)

except KeyboardInterrupt:
    print("Gateway Bridge stopped")

finally:
    gateway.close()
