from datetime import datetime

import pytest

from custom_components.solax_modbus.const import (
    BaseModbusSensorEntityDescription,
    make_unique_id,
    value_function_battery_input,
    value_function_battery_output,
    value_function_firmware,
    value_function_grid_export,
    value_function_grid_import,
    value_function_pv_power_total,
    value_function_rtc,
    value_function_time_hhmm,
    value_function_time_mmhh,
    value_function_time_words,
)


class MockDescription:
    def __init__(self, key: str, unique_id_key: str | None = None) -> None:
        self.key = key
        self.unique_id_key = unique_id_key


def test_value_function_pv_power_total() -> None:
    # Test normal summation
    datadict = {
        "pv_power_1": 100,
        "pv_power_2": 200,
        "pv_power_3": 50,
    }
    assert value_function_pv_power_total(0, None, datadict) == 350

    # Test with missing keys (should stop at first missing)
    datadict_partial = {
        "pv_power_1": 100,
        # pv_power_2 missing
        "pv_power_3": 50,
    }
    assert value_function_pv_power_total(0, None, datadict_partial) == 100

    # Test empty
    assert value_function_pv_power_total(0, None, {}) == 0


def test_value_function_battery_output() -> None:
    # Negative value means output (discharging)
    datadict = {"battery_power_charge": -500}
    assert value_function_battery_output(0, None, datadict) == 500

    # Positive value means input (charging) -> output should be 0
    datadict = {"battery_power_charge": 500}
    assert value_function_battery_output(0, None, datadict) == 0


def test_value_function_battery_input() -> None:
    # Positive value means input (charging)
    datadict = {"battery_power_charge": 500}
    assert value_function_battery_input(0, None, datadict) == 500

    # Negative value means output (discharging) -> input should be 0
    datadict = {"battery_power_charge": -500}
    assert value_function_battery_input(0, None, datadict) == 0


def test_value_function_grid_import() -> None:
    # Negative value means import
    datadict = {"measured_power": -1000}
    assert value_function_grid_import(0, None, datadict) == 1000

    # Positive value means export -> import should be 0
    datadict = {"measured_power": 1000}
    assert value_function_grid_import(0, None, datadict) == 0


def test_value_function_grid_export() -> None:
    # Positive value means export
    datadict = {"measured_power": 1000}
    assert value_function_grid_export(0, None, datadict) == 1000

    # Negative value means import -> export should be 0
    datadict = {"measured_power": -1000}
    assert value_function_grid_export(0, None, datadict) == 0


def test_value_function_rtc() -> None:
    # Format: (seconds, minutes, hours, days, months, years)
    # Note: The function expects a tuple/list of these values
    # Test case: 2023-10-25 14:30:45, stamped with the host's local timezone
    initval = (45, 30, 14, 25, 10, 23)
    expected = datetime(2023, 10, 25, 14, 30, 45, tzinfo=datetime.now().astimezone().tzinfo)
    result = value_function_rtc(initval, None, {})
    assert result == expected
    assert result.tzinfo is not None

    # Test invalid date handling (should return None/pass)
    initval_invalid = (99, 99, 99, 99, 99, 99)
    assert value_function_rtc(initval_invalid, None, {}) is None


def test_value_function_time_mmhh() -> None:
    # Format: high byte = minutes, low byte = hours
    val = (30 << 8) + 14
    assert value_function_time_mmhh(val, None, {}) == "14:30"


def test_value_function_time_hhmm() -> None:
    # Format: high byte = hours, low byte = minutes
    val = (14 << 8) + 30
    assert value_function_time_hhmm(val, None, {}) == "14:30"


def test_value_function_time_words() -> None:
    # Format: [high word, low word] = [hours, minutes]
    val = [14, 30]
    assert value_function_time_words(val, None, {}) == "14:30"


def test_value_function_firmware() -> None:
    # Code: m = initval % 256, h = initval >> 8
    # return f"{h}.{m:02d}"

    # Test 2.05
    # h = 2, m = 5
    val = (2 << 8) + 5
    assert value_function_firmware(val, None, {}) == "2.05"


def test_entity_description_instantiation() -> None:
    # Verify we can instantiate the base class with defaults
    desc = BaseModbusSensorEntityDescription(
        name="Test Sensor",
        key="test_sensor",
    )
    assert desc.name == "Test Sensor"
    assert desc.key == "test_sensor"
    assert desc.register == -1  # Default value
    assert desc.allowedtypes == 0  # Default value


@pytest.mark.parametrize(
    ("hub_name", "desc", "expected_id"),
    [
        ("this_hub", BaseModbusSensorEntityDescription(key="test_sensor"), "this_hub_test_sensor"),
        ("this_hub", BaseModbusSensorEntityDescription(key="test_sensor", unique_id_key=None), "this_hub_test_sensor"),
        ("this_hub", BaseModbusSensorEntityDescription(key="test_sensor", unique_id_key="old_key"), "this_hub_old_key"),
        ("another_hub", BaseModbusSensorEntityDescription(key="test_sensor"), "another_hub_test_sensor"),
        ("another_hub", BaseModbusSensorEntityDescription(key="test_sensor", unique_id_key="old_key"), "another_hub_old_key"),
    ],
)
def test_entity_unique_id(hub_name: str, desc: BaseModbusSensorEntityDescription, expected_id: str) -> None:
    # Verify we can instantiate the base class with defaults
    unique_id = make_unique_id(hub_name, desc)
    assert unique_id == expected_id
