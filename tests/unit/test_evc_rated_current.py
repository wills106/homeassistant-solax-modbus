"""Rated-current derivation for the SolaX EV charger plugin.

The rated current feeds max_key="rated_current" on the current controls, so a
wrong value silently caps Charge Current / Max Charge Current in Home Assistant.
Documented nameplate ratings must win over the watts/(phases*230) derivation,
which truncates the 7.2 kW X1 unit to 31 A instead of its actual 32 A.
"""

from unittest.mock import Mock

import pytest
from homeassistant.const import CONF_NAME

from custom_components.solax_modbus import SolaXModbusHub, plugin_solax_ev_charger
from custom_components.solax_modbus.const import CONF_INTERFACE
from custom_components.solax_modbus.plugin_solax_ev_charger import value_function_rated_current
from tests.conftest import MockHub, MockModbusResponse


@pytest.mark.parametrize(
    ("power_rating", "phase_type", "expected"),
    [
        ("7 kW", "Single Phase", 32.0),
        ("4.6 kW", "Single Phase", 20.0),
        ("7.6 kW", "Single Phase", 32.0),
        ("9.6 kW", "Single Phase", 40.0),
        ("11.5 kW", "Single Phase", 48.0),
        ("11 kW", "Three Phase", 16.0),
        ("22 kW", "Three Phase", 32.0),
    ],
)
def test_documented_nameplate_ratings(power_rating: str, phase_type: str, expected: float) -> None:
    data = {"power_rating": power_rating, "phase_type": phase_type}
    assert value_function_rated_current(None, None, data) == expected


@pytest.mark.parametrize(
    ("power_rating", "phase_type", "expected"),
    [
        ("6 kW", "Single Phase", 26.0),
        ("6 kW", "Three Phase", 9.0),
        ("7 kW", "Three Phase", 10.0),
    ],
)
def test_underived_combinations_fall_back_to_calculation(power_rating: str, phase_type: str, expected: float) -> None:
    data = {"power_rating": power_rating, "phase_type": phase_type}
    assert value_function_rated_current(None, None, data) == expected


def test_unknown_power_rating_returns_none() -> None:
    assert value_function_rated_current(None, None, {"power_rating": None, "phase_type": "Single Phase"}) is None
    assert value_function_rated_current(None, None, {}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prefix", "rating", "phase", "expected_power", "expected_current"),
    [
        ("5030M", 3, 1, "22 kW", 32.0),
        ("5030M", 3, 0, "22 kW", 32.0),
        ("5030M", 2, 1, "22 kW", 32.0),
        ("5030M", 99, 1, None, None),
        ("5030B", 3, 1, "6 kW", 9.0),
        ("50207", 3, 0, "6 kW", 26.0),
        ("C322", 3, 1, "6 kW", 9.0),
    ],
)
async def test_charger_power_rating(
    mock_hub: MockHub,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    rating: int,
    phase: int,
    expected_power: str | None,
    expected_current: float | None,
) -> None:
    """Decode 0x21 and 0x22 after model detection, before any holding-register poll."""
    serial = prefix.ljust(14, "0").encode()
    mock_hub.configure_read(1, 0x600, 7, MockModbusResponse([int.from_bytes(serial[i : i + 2], "big") for i in range(0, 14, 2)]))
    mock_hub.configure_read(1, 0x25, 1, MockModbusResponse([611]))
    entry = Mock(options={CONF_NAME: "test", CONF_INTERFACE: "test"})
    hub = SolaXModbusHub(Mock(), plugin_solax_ev_charger, entry)
    monkeypatch.setattr(hub, "async_read_holding_registers", mock_hub.async_read_holding_registers)
    monkeypatch.setattr(hub, "async_read_input_registers", mock_hub.async_read_input_registers)
    await hub.plugin.async_determineInverterType(hub, {})

    sensors = {sensor.key: sensor for sensor in hub.plugin.SENSOR_TYPES}
    fresh: set[str] = set()
    for key, raw in (("power_rating", rating), ("phase_type", phase)):
        hub.treat_address(hub.data, [raw], 0, sensors[key], fresh_keys=fresh)
    hub.evaluate_computed_sensor(sensors["rated_current"], hub.data, fresh)

    assert (hub.data["power_rating"], hub.data.get("rated_current")) == (expected_power, expected_current)
