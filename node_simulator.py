from api.gateway.bridge import process_message


# Simulated room nodes
NODES = {
    "101": {
        "occupancy": "AVAILABLE",
        "assistance": "NONE",
        "emergency": "0"
    },
    "102": {
        "occupancy": "AVAILABLE",
        "assistance": "NONE",
        "emergency": "0"
    }
}


def send_status(room_number):
    node = NODES[room_number]

    packet = (
        f"RX|STATUS|{room_number}|"
        f"{node['occupancy']}|"
        f"{node['assistance']}|"
        f"{node['emergency']}"
    )

    print(f"\nSIMULATED TX: {packet}")

    # Pass packet to the actual bridge processor
    process_message(packet)


def display_nodes():
    print("\n========== ROOM NODES ==========")

    for room_number, node in NODES.items():
        print(
            f"Room {room_number} | "
            f"{node['occupancy']} | "
            f"Help: {node['assistance']} | "
            f"Emergency: {node['emergency']}"
        )

    print("================================")


def display_menu():
    print("\n1. Set room as OCCUPIED")
    print("2. Set room as AVAILABLE")
    print("3. Request assistance")
    print("4. Clear assistance state")
    print("5. Activate simulated emergency")
    print("6. Clear simulated emergency")
    print("7. Resend current status")
    print("8. Send all node statuses")
    print("0. Exit")


def main():
    print("ROOM NODE SIMULATOR STARTED")
    print("Physical hardware is not required.")

    while True:
        display_nodes()
        display_menu()

        choice = input("\nSelect action: ").strip()

        if choice == "0":
            print("Simulator stopped.")
            break

        if choice == "8":
            for room_number in NODES:
                send_status(room_number)
            continue

        if choice not in ("1", "2", "3", "4", "5", "6", "7"):
            print("Invalid action.")
            continue

        room_number = input(
            "Enter room number: "
        ).strip()

        if room_number not in NODES:
            print("Room does not exist.")
            continue

        node = NODES[room_number]

        if choice == "1":
            node["occupancy"] = "OCCUPIED"

        elif choice == "2":
            node["occupancy"] = "AVAILABLE"

        elif choice == "3":
            node["assistance"] = "REQUESTED"

        elif choice == "4":
            node["assistance"] = "NONE"

        elif choice == "5":
            node["emergency"] = "1"

        elif choice == "6":
            node["emergency"] = "0"

        send_status(room_number)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nSimulator stopped.")
