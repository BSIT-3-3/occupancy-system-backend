"""Explicit process-local physical transmission modes for installed launchers."""


def launcher_config(mode):
    if mode is None:
        return None
    if mode not in ("STATUS", "DEMO"):
        raise ValueError("Invalid deployment launcher mode")
    demo = mode == "DEMO"
    return {
        "EM1_PHYSICAL_TEST_PREP_ENABLED": demo,
        "EM1_PHYSICAL_TEST_TRANSMIT_ENABLED": demo,
    }
