"""Regression coverage for the SolaX startup-zero sensor set."""

from typing import Any

import pytest

from custom_components.solax_modbus.const import BaseModbusSensorEntityDescription
from custom_components.solax_modbus.plugin_solax import AC, GEN5, GEN6, SENSOR_TYPES_MAIN, X1, X3, plugin_instance

from .test_poll_snapshot import make_hub


def _computed_description(key: str) -> Any:
    return next(descr for descr in SENSOR_TYPES_MAIN if descr.key == key and descr.register < 0)


def _hub_with_data(data: dict[str, Any]) -> Any:
    hub = make_hub()
    hub.data.update(data)
    hub.sensorDescriptions.update({key: BaseModbusSensorEntityDescription(key=key) for key in data})
    return hub


@pytest.mark.parametrize(
    "key",
    [
        "bms_max_charge",
        "battery_voltage_cell_difference",
        "house_load",
        "remaining_battery_capacity",
    ],
)
def test_affected_solax_sensor_stays_unknown_without_inputs(key: str) -> None:
    hub = _hub_with_data({})
    descr = _computed_description(key)

    assert hub.evaluate_computed_sensor(descr, hub.data, force=True) is False
    assert key not in hub.data


@pytest.mark.parametrize("generation", [GEN5, GEN6], ids=["gen5", "gen6"])
@pytest.mark.parametrize("phases", [X1, X3], ids=["x1", "x3"])
def test_ac_bms2_stays_unknown_when_selected_voltage_is_not_in_profile(generation: int, phases: int) -> None:
    hub = _hub_with_data({"bms_2_charge_max_current": 20})
    hub.sensorDescriptions = {
        descr.key: descr
        for descr in SENSOR_TYPES_MAIN
        if plugin_instance.matchInverterWithMask(AC | generation | phases, descr.allowedtypes, blacklist=descr.blacklist)
    }
    descr = hub.sensorDescriptions["bms_2_max_charge"]
    assert "bms_2_charge_max_current" in hub.sensorDescriptions
    assert "battery_2_voltage_charge" not in hub.sensorDescriptions

    assert hub.evaluate_computed_sensor(descr, hub.data, set(hub.data), force=True) is False
    assert descr.key not in hub.data


@pytest.mark.parametrize(
    ("key", "data", "expected"),
    [
        ("bms_max_charge", {"battery_voltage_charge": 230, "bms_charge_max_current": 20}, 4600),
        ("battery_voltage_cell_difference", {"cell_voltage_high": 3.5, "cell_voltage_low": 3.4}, 0.1),
        ("house_load", {"inverter_power": 2500, "measured_power": 1000}, 1500),
        (
            "remaining_battery_capacity",
            {"bms_battery_capacity": 23040, "bms_2_battery_capacity": 0, "chargeable_battery_capacity": 8755},
            14285,
        ),
    ],
)
def test_affected_solax_sensor_computes_after_inputs_are_ready(key: str, data: dict[str, Any], expected: float) -> None:
    hub = _hub_with_data(data)
    descr = _computed_description(key)

    assert hub.evaluate_computed_sensor(descr, hub.data, set(data), force=True) is True
    assert hub.data[key] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("source_data", "dest", "expected"),
    [
        ({"bms_max_discharge": 1000}, "battery_max_discharge_power", 1000),
        ({"bms_max_charge": 2000}, "battery_max_charge_power", 2000),
        ({"bms_max_discharge": 2000, "bms_2_max_discharge": 1000}, "battery_max_discharge_power", 3000),
        ({"bms_max_charge": 2500, "bms_2_max_charge": 1500}, "battery_max_charge_power", 4000),
        ({"battery_max_discharge_power_raw": 5000, "bms_max_discharge": 1000}, "battery_max_discharge_power", 5000),
        ({"battery_max_charge_power_raw": 6000, "bms_2_max_charge": 1500}, "battery_max_charge_power", 6000),
    ],
)
def test_battery_max_charge_power_fallback_to_bms(source_data: dict[str, Any], dest: str, expected: int) -> None:
    hub = _hub_with_data(source_data)
    descr = _computed_description(dest)
    assert hub.evaluate_computed_sensor(descr, hub.data, set(hub.data))
    assert hub.data[descr.key] == expected
