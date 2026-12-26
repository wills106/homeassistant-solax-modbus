"""Regression tests for the Growatt battery temperature scale."""

from custom_components.solax_modbus.plugin_growatt import SENSOR_TYPES


def test_battery_temperature_uses_whole_degrees() -> None:
    """Register 1040 already reports whole degrees, e.g. raw 28 is 28 °C."""
    descriptions = [
        description
        for description in SENSOR_TYPES
        if description.key == "battery_temperature" and description.register == 1040
    ]

    assert len(descriptions) == 1
    assert descriptions[0].scale == 1
    assert descriptions[0].rounding == 0
