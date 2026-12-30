"""Sofar reactive power control writes 0x1105-0x1108 as one block."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers.device_registry import DeviceInfo

from custom_components.solax_modbus import SolaXModbusHub, plugin_sofar
from custom_components.solax_modbus.button import SolaXModbusButton
from custom_components.solax_modbus.const import DOMAIN, REGISTER_S16, REGISTER_U16, WRITE_DATA_LOCAL, WRITE_MULTI_MODBUS
from custom_components.solax_modbus.modbus_transport import NativeModbusTransport
from custom_components.solax_modbus.pymodbus_compat import ADDR_KW

READBACK = {
    "power_control": 0,
    "active_power_export_limit": 100.0,
    "active_power_import_limit": 100.0,
}


def make_hub(client: Any, data: dict[str, Any]) -> Any:
    hub = cast(Any, object.__new__(SolaXModbusHub))
    hub._name = "Sofar"
    hub.plugin = SimpleNamespace(order32="big")
    hub._transport = NativeModbusTransport(client)
    hub._lock = asyncio.Lock()
    hub._inflight_tasks = set()
    hub._stopping = False
    hub.data = data
    return hub


def test_reactive_power_descriptions() -> None:
    button = next(description for description in plugin_sofar.BUTTON_TYPES if description.key == "reactive_power_update")
    assert button.register == 0x1105
    assert button.write_method == WRITE_MULTI_MODBUS
    assert button.depends_on == ["power_control", "active_power_export_limit", "active_power_import_limit"]

    select = next(description for description in plugin_sofar.SELECT_TYPES if description.key == "reactive_power_mode")
    assert select.write_method == WRITE_DATA_LOCAL
    assert select.option_dict == {value: name for name, value in plugin_sofar.REACTIVE_POWER_MODES.items()}

    number = next(description for description in plugin_sofar.NUMBER_TYPES if description.key == "reactive_power_setpoint")
    assert number.write_method == WRITE_DATA_LOCAL
    assert (number.native_min_value, number.native_max_value, number.native_step) == (-100, 100, 0.1)

    sensors = {description.key: description for description in plugin_sofar.SENSOR_TYPES}
    assert sensors["power_control"].register == 0x1105
    assert sensors["active_power_export_limit"].register == 0x1106
    assert sensors["active_power_import_limit"].register == 0x1107
    assert sensors["reactive_power_setting"].register == 0x1108
    assert sensors["reactive_power_setting"].register_data_type == REGISTER_S16
    assert sensors["reactive_power_setting"].scale == 0.1


@pytest.mark.parametrize(
    ("mode", "setpoint", "expected"),
    [
        ("Disabled", 3.5, [0x00, 1000, 1000, 0]),
        (0, 3.5, [0x00, 1000, 1000, 0]),
        ("Enabled", 3.5, [0x02, 1000, 1000, 35]),
        ("Enabled + SVG", 3.5, [0x0A, 1000, 1000, 35]),
        (0x0A, 3.5, [0x0A, 1000, 1000, 35]),
        ("Enabled + SVG", -5, [0x0A, 1000, 1000, -50]),
        ("Enabled + SVG", 250, [0x0A, 1000, 1000, 1000]),
        ("Enabled + SVG", -250, [0x0A, 1000, 1000, -1000]),
        ("Enabled + SVG", None, [0x0A, 1000, 1000, 0]),
        ("Unknown", 3.5, [0x00, 1000, 1000, 0]),
    ],
)
def test_reactive_power_payload(mode: Any, setpoint: Any, expected: list[int]) -> None:
    datadict = {**READBACK, "reactive_power_mode": mode, "reactive_power_setpoint": setpoint}

    payload = plugin_sofar.value_function_reactive_power_control(0, None, datadict)

    assert [register_type for register_type, _ in payload] == [REGISTER_U16, REGISTER_U16, REGISTER_U16, REGISTER_S16]
    assert [value for _, value in payload] == expected


def test_active_power_fields_are_written_back_as_read() -> None:
    datadict = {
        "power_control": 0x07,
        "active_power_export_limit": 30.0,
        "active_power_import_limit": 80.5,
        "reactive_power_mode": "Enabled + SVG",
        "reactive_power_setpoint": 2,
    }

    payload = plugin_sofar.value_function_reactive_power_control(0, None, datadict)

    # Only the active power enable bit is kept; the reactive bits are replaced by the selected mode.
    assert [value for _, value in payload] == [0x0B, 300, 805, 20]


@pytest.mark.parametrize(
    "missing",
    [
        {"power_control": None},
        {"active_power_export_limit": None},
        {"active_power_import_limit": "unknown"},
        {"active_power_export_limit": 6553.5},
    ],
)
def test_no_payload_without_valid_readback(missing: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    datadict = {**READBACK, **missing, "reactive_power_mode": "Enabled + SVG", "reactive_power_setpoint": 3.5}

    assert plugin_sofar.value_function_reactive_power_control(0, None, datadict) is None
    assert "Reactive power control not written" in caplog.text


def test_no_payload_before_first_poll() -> None:
    datadict = {"reactive_power_mode": "Enabled + SVG", "reactive_power_setpoint": 3.5}

    assert plugin_sofar.value_function_reactive_power_control(0, None, datadict) is None


@pytest.mark.asyncio
async def test_update_button_writes_one_block_with_fc16() -> None:
    description = next(description for description in plugin_sofar.BUTTON_TYPES if description.key == "reactive_power_update")
    client = SimpleNamespace(
        connected=True,
        write_register=AsyncMock(),
        write_registers=AsyncMock(return_value=SimpleNamespace(isError=lambda: False)),
    )
    hub = make_hub(client, {**READBACK, "reactive_power_mode": "Enabled + SVG", "reactive_power_setpoint": -1.0})
    button = SolaXModbusButton("Sofar", hub, 1, DeviceInfo(identifiers={(DOMAIN, "test")}), description)

    await button.async_press()

    # -1.0 % is -10 in the signed 0.1 % register, 0xFFF6 on the wire.
    client.write_registers.assert_awaited_once_with(address=0x1105, values=[0x0A, 1000, 1000, 0xFFF6], **{ADDR_KW: 1})
    client.write_register.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_button_does_not_write_without_readback() -> None:
    description = next(description for description in plugin_sofar.BUTTON_TYPES if description.key == "reactive_power_update")
    client = SimpleNamespace(connected=True, write_register=AsyncMock(), write_registers=AsyncMock())
    hub = make_hub(client, {"reactive_power_mode": "Enabled + SVG", "reactive_power_setpoint": 3.5})
    button = SolaXModbusButton("Sofar", hub, 1, DeviceInfo(identifiers={(DOMAIN, "test")}), description)

    await button.async_press()

    client.write_registers.assert_not_awaited()
    client.write_register.assert_not_awaited()
