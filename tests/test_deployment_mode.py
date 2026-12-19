import pytest

from services.deployment_mode import launcher_config


def test_launcher_mode_sets_both_backend_gates_together():
    assert launcher_config("STATUS") == {
        "EM1_PHYSICAL_TEST_PREP_ENABLED": False,
        "EM1_PHYSICAL_TEST_TRANSMIT_ENABLED": False,
    }
    assert launcher_config("DEMO") == {
        "EM1_PHYSICAL_TEST_PREP_ENABLED": True,
        "EM1_PHYSICAL_TEST_TRANSMIT_ENABLED": True,
    }


def test_manual_backend_start_preserves_existing_configuration():
    assert launcher_config(None) is None
    with pytest.raises(ValueError):
        launcher_config("UNKNOWN")
