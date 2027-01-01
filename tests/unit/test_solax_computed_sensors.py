"""Regression coverage for the SolaX startup-zero sensor set."""

from typing import Any

import pytest

from custom_components.solax_modbus.const import BaseModbusSensorEntityDescription
from custom_components.solax_modbus.plugin_solax import SENSOR_TYPES_MAIN

from .test_poll_snapshot import make_hub


def _computed_description(key: str) -> Any:
    return next(descr for descr in SENSOR_TYPES_MAIN if descr.key == key and descr.register < 0)


def _hub_with_data(data: dict[str, Any]) -> Any:
    hub = make_hub()
    hub.data.update(data)
    hub.sensorDescriptions.update({key: BaseModbusSensorEntityDescription(key=key) for key in data})
    return hub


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


@pytest.mark.parametrize(
    ("parallel_setting", "count", "capacities", "expected"),
    [
        ("Free", 0, [40], 40),  # Inverter count ignored when not in parallel mode
        ("Slave", 2, [30, 20, 10], 30),  # Slaves always use main entity as they have no PM registers
        ("Master", 1, [30, 20, 10], 30),  # Uses lowest SoC of active slave devices.
        ("Master", 2, [30, 20, 10], 20),
        ("Master", 3, [30, 20, 10], 10),
    ],
)
def test_parallel_mode_battery_capacity(parallel_setting: str, count: int, capacities: list[int], expected: int) -> None:
    source_data = {
        "parallel_setting": parallel_setting,
        "pm_inverter_count": count,
        "battery_capacity": capacities[0] if len(capacities) >= 1 else None,
        "pm_i2_battery_capacity_charge": capacities[1] if len(capacities) >= 2 else None,
        "pm_i3_battery_capacity_charge": capacities[2] if len(capacities) >= 3 else None,
    }
    hub = _hub_with_data(source_data)
    descr = _computed_description("pm_battery_capacity")
    assert hub.evaluate_computed_sensor(descr, hub.data, set(hub.data))
    assert hub.data[descr.key] == expected
