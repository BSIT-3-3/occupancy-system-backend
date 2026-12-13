"""Interactive simulator for Room Nodes communicating through the Gateway Bridge."""

import math
import os
import threading

from api.gateway.bridge import process_message

DEFAULT_TRANSMISSION_INTERVAL_SECONDS = 30.0
TRANSMISSION_INTERVAL_ENV = "NODE_SIMULATOR_INTERVAL_SECONDS"


def _configured_interval():
    raw_value = os.getenv(
        TRANSMISSION_INTERVAL_ENV,
        str(DEFAULT_TRANSMISSION_INTERVAL_SECONDS),
    )
    try:
        interval = float(raw_value)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"{TRANSMISSION_INTERVAL_ENV} must be a positive number"
        ) from error
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError(f"{TRANSMISSION_INTERVAL_ENV} must be a positive number")
    return interval


# Simulated room nodes; room numbers must match the Gateway Bridge mappings.
NODES = {
    "101": {
        "occupancy": "AVAILABLE",
        "assistance": "NONE",
        "emergency": "0",
    },
    "102": {
        "occupancy": "AVAILABLE",
        "assistance": "NONE",
        "emergency": "0",
    },
}


class NodeSimulator:
    """Manage thread-safe simulated node state and one worker per room node."""

    def __init__(self, nodes, message_processor, interval_seconds, output=print):
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.nodes = nodes
        self.message_processor = message_processor
        self.interval_seconds = interval_seconds
        self.output = output
        self._state_lock = threading.RLock()
        self._bridge_lock = threading.Lock()
        self._transmissions = {
            room_number: {
                "state": "STOPPED",
                "thread": None,
                "stop": None,
                "wake": None,
            }
            for room_number in nodes
        }

    def start_node(self, room_number):
        with self._state_lock:
            transmission = self._transmissions.get(room_number)
            if transmission is None:
                return False
            thread = transmission["thread"]
            if thread is not None and thread.is_alive():
                self.output(f"Room {room_number} worker already exists; state={transmission['state']}.")
                return False

            stop_event = threading.Event()
            wake_event = threading.Event()
            worker = threading.Thread(
                target=self._run_node,
                args=(room_number, stop_event, wake_event),
                name=f"NodeSimulator-{room_number}",
                daemon=False,
            )
            transmission.update(
                state="RUNNING",
                thread=worker,
                stop=stop_event,
                wake=wake_event,
            )
            wake_event.set()  # Send the current state immediately on start.
            worker.start()
            return True

    def add_node(self, room_number, initial_state=None):
        """Add one status worker without restarting existing Room Nodes."""
        with self._state_lock:
            if room_number in self.nodes:
                return False
            self.nodes[room_number] = dict(initial_state or {
                "occupancy": "AVAILABLE", "assistance": "NONE", "emergency": "0"})
            self._transmissions[room_number] = {
                "state": "STOPPED", "thread": None, "stop": None, "wake": None}
        return self.start_node(room_number)

    def remove_node(self, room_number):
        """Stop one worker after authenticated discovery removes its device."""
        with self._state_lock:
            transmission = self._transmissions.get(room_number)
            if transmission is None:
                return False
            transmission["state"] = "STOPPED"
            if transmission["stop"] is not None:
                transmission["stop"].set()
            if transmission["wake"] is not None:
                transmission["wake"].set()
            worker = transmission["thread"]
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2)
            if worker.is_alive():
                raise RuntimeError("Simulated status worker did not stop")
        with self._state_lock:
            self._transmissions.pop(room_number, None)
            self.nodes.pop(room_number, None)
        return True

    def pause_node(self, room_number):
        with self._state_lock:
            transmission = self._transmissions.get(room_number)
            if transmission is None or transmission["state"] != "RUNNING":
                return False
            transmission["state"] = "PAUSED"
            transmission["wake"].set()
            return True

    def resume_node(self, room_number):
        with self._state_lock:
            transmission = self._transmissions.get(room_number)
            if transmission is None or transmission["state"] != "PAUSED":
                return False
            if transmission["thread"] is None or not transmission["thread"].is_alive():
                transmission["state"] = "STOPPED"
                return False
            transmission["state"] = "RUNNING"
            transmission["wake"].set()  # Immediately report the latest state.
            return True

    def transmission_state(self, room_number):
        with self._state_lock:
            transmission = self._transmissions.get(room_number)
            return transmission["state"] if transmission else "UNKNOWN ROOM"

    def node_states(self):
        with self._state_lock:
            return {room_number: dict(node) for room_number, node in self.nodes.items()}

    def update_node(self, room_number, field, value):
        """Update a node and wake its worker when communication is active."""
        if field not in ("occupancy", "assistance", "emergency"):
            raise ValueError("Unsupported node state field")
        with self._state_lock:
            node = self.nodes.get(room_number)
            if node is None:
                return False
            node[field] = value
            transmission = self._transmissions[room_number]
            active = transmission["state"] == "RUNNING"
            wake_event = transmission["wake"] if active else None
        if wake_event is not None:
            wake_event.set()
        return active

    def request_transmission(self, room_number):
        """Request an immediate frame without blocking the interactive menu."""
        with self._state_lock:
            transmission = self._transmissions.get(room_number)
            if transmission is None or transmission["state"] != "RUNNING":
                return False
            transmission["wake"].set()
            return True

    def start_all(self):
        return [room for room in self.nodes if self.start_node(room)]

    def transmit_all_active(self):
        return [
            room
            for room in self.nodes
            if self.request_transmission(room)
        ]

    def stop_all(self, timeout=None):
        with self._state_lock:
            workers = []
            for transmission in self._transmissions.values():
                stop_event = transmission["stop"]
                wake_event = transmission["wake"]
                if stop_event is not None:
                    stop_event.set()
                if wake_event is not None:
                    wake_event.set()
                thread = transmission["thread"]
                if thread is not None:
                    workers.append(thread)
                transmission["state"] = "STOPPED"

        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout)

    def _run_node(self, room_number, stop_event, wake_event):
        try:
            while not stop_event.is_set():
                wake_event.wait(self.interval_seconds)
                wake_event.clear()
                if stop_event.is_set():
                    break
                if self.transmission_state(room_number) != "RUNNING":
                    continue
                self._transmit_current_state(room_number)
        finally:
            with self._state_lock:
                transmission = self._transmissions[room_number]
                if transmission["thread"] is threading.current_thread():
                    transmission["state"] = "STOPPED"

    def _transmit_current_state(self, room_number):
        # The single Bridge lock protects its process-global duplicate-suppression
        # caches when multiple independent node workers transmit concurrently.
        with self._bridge_lock:
            with self._state_lock:
                transmission = self._transmissions[room_number]
                if transmission["state"] != "RUNNING":
                    return
                node = dict(self.nodes[room_number])
            packet = (
                f"RX|STATUS|{room_number}|{node['occupancy']}|"
                f"{node['assistance']}|{node['emergency']}"
            )
            self.output(f"\nSIMULATED TX: {packet}")
            try:
                self.message_processor(packet)
            except Exception as error:  # noqa: BLE001 -- keep the independent status worker alive
                # Keep this node's reporting worker alive; Bridge/API failures are
                # expected to be isolated by the Bridge, but report unexpected errors.
                self.output(
                    f"Room {room_number} transmission failed: {type(error).__name__}"
                )


_simulator = NodeSimulator(
    NODES,
    process_message,
    _configured_interval(),
)


def send_status(room_number):
    """Compatibility helper: queue an immediate frame for a running node."""
    return _simulator.request_transmission(room_number)


def display_nodes():
    print("\n========== ROOM NODES ==========")
    for room_number, node in _simulator.node_states().items():
        print(
            f"Room {room_number} | {node['occupancy']} | "
            f"Help: {node['assistance']} | Emergency: {node['emergency']} | "
            f"Transmission: {_simulator.transmission_state(room_number)}"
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
    print("8. Send all active node statuses")
    print("9. Start periodic transmission for a node")
    print("10. Pause a node")
    print("11. Resume a node")
    print("12. Inspect node transmission state")
    print("0. Exit")


def _select_room():
    room_number = input("Enter room number: ").strip()
    if room_number not in NODES:
        print("Room does not exist.")
        return None
    return room_number


def main():
    print("ROOM NODE SIMULATOR STARTED")
    print("Physical hardware is not required.")
    print(
        "Periodic interval: "
        f"{_simulator.interval_seconds:g} second(s) "
        f"(configure with {TRANSMISSION_INTERVAL_ENV})."
    )

    try:
        while True:
            display_nodes()
            display_menu()
            choice = input("\nSelect action: ").strip()

            if choice == "0":
                break
            if choice == "8":
                active_rooms = _simulator.transmit_all_active()
                if not active_rooms:
                    print("No nodes are currently transmitting.")
                continue
            if choice not in ("1", "2", "3", "4", "5", "6", "7", "9", "10", "11", "12"):
                print("Invalid action.")
                continue

            room_number = _select_room()
            if room_number is None:
                continue

            if choice == "9":
                if not _simulator.start_node(room_number):
                    print(f"Room {room_number} is already started or unavailable.")
                continue
            if choice == "10":
                if not _simulator.pause_node(room_number):
                    print(f"Room {room_number} is not currently running.")
                continue
            if choice == "11":
                if not _simulator.resume_node(room_number):
                    print(f"Room {room_number} is not paused.")
                continue
            if choice == "12":
                print(
                    f"Room {room_number} transmission state: "
                    f"{_simulator.transmission_state(room_number)}"
                )
                continue

            if choice == "7":
                if not send_status(room_number):
                    print("Node is paused or stopped; start/resume it first.")
                continue

            state_changes = {
                "1": ("occupancy", "OCCUPIED"),
                "2": ("occupancy", "AVAILABLE"),
                "3": ("assistance", "REQUESTED"),
                "4": ("assistance", "NONE"),
                "5": ("emergency", "1"),
                "6": ("emergency", "0"),
            }
            field, value = state_changes[choice]
            if not _simulator.update_node(room_number, field, value):
                print(
                    f"Room {room_number} is paused or stopped; "
                    "state changed locally and will transmit on start/resume."
                )
    except KeyboardInterrupt:
        print("\nSimulator interrupted.")
    finally:
        _simulator.stop_all()
        print("Simulator stopped.")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--em1-simulation", action="store_true")
    parser.add_argument("--em1-desktop-harness", action="store_true")
    parser.add_argument("--storage")
    parser.add_argument("--initialize", action="store_true")
    parser.add_argument("--port", type=int, default=int(os.getenv("EM1_SIM_PORT", "5001")))
    arguments = parser.parse_args()
    if arguments.em1_simulation and arguments.em1_desktop_harness:
        parser.error("Choose one EM1 simulator mode")
    if arguments.em1_simulation or arguments.em1_desktop_harness:
        if not arguments.storage:
            parser.error("--storage is required for isolated EM1 simulation")
        from simulation.console import run
        run(arguments.storage, network=arguments.em1_desktop_harness,
            initialize=arguments.initialize, port=arguments.port)
    else:
        from simulation.development import enabled
        if enabled():
            if os.getenv("EM1_DEV_DYNAMIC_ENABLED") == "1":
                from simulation.dynamic_runtime import run
            else:
                from simulation.dev_runtime import run
            run(NodeSimulator, _configured_interval())
        else:
            main()
