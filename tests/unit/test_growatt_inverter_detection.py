import logging
from typing import Any

import pytest

from custom_components.solax_modbus.plugin_growatt import (
    AC,
    FIRMWARE_PREFIX_TYPES,
    GEN2,
    GEN3,
    GEN4,
    HYBRID,
    MPPT8,
    NO_VPP,
    PV,
    SENSOR_TYPES,
    SERIAL_PREFIX_TYPES,
    SPF,
    VPP,
    X1,
    X3,
)
from custom_components.solax_modbus.plugin_growatt import plugin_instance as growatt_plugin


class GrowattResponse:
    def __init__(self, value: str | None, count: int = 5) -> None:
        encoded = (value or "").encode("ascii").ljust(10, b"\x00")
        self.registers = [int.from_bytes(encoded[offset : offset + 2], byteorder="big") for offset in range(0, 10, 2)][:count]

    def isError(self) -> bool:
        return False


class GrowattHub:
    def __init__(self, responses: dict[int, str | None]) -> None:
        self.name = "Growatt"
        self._modbus_addr = 1
        self.seriesnumber: str | None = None
        self.responses = responses
        self.read_addresses: list[int] = []

    async def async_read_holding_registers(self, unit: int, address: int, count: int, **kwargs: Any) -> GrowattResponse:
        assert unit == self._modbus_addr
        if count == 1:
            # VPP protocol version probe (register 30099): answer 0, i.e. no VPP support.
            return GrowattResponse("", count=1)
        assert count == 5
        self.read_addresses.append(address)
        return GrowattResponse(self.responses.get(address))


CONFIG: dict[str, Any] = {"read_eps": False, "read_dcb": False, "read_vpp": False}


@pytest.mark.asyncio
async def test_tj1_firmware_selects_existing_three_phase_pv_profile() -> None:
    hub = GrowattHub({9: "TJ1.0"})

    invertertype = await growatt_plugin.create_hub_instance().async_determineInverterType(hub, CONFIG)

    assert invertertype == PV | GEN2 | X3
    assert hub.seriesnumber == "TJ1.0"
    assert hub.read_addresses == [3001, 209, 23, 9]


@pytest.mark.asyncio
@pytest.mark.parametrize("firmware", ["TN1.0ZBBA", "TN1.0\x00ZBBA"])
async def test_tn1_firmware_selects_eight_mppt_three_phase_pv_profile(firmware: str) -> None:
    hub = GrowattHub({9: firmware})
    plugin = growatt_plugin.create_hub_instance()

    invertertype = await plugin.async_determineInverterType(hub, CONFIG)

    assert invertertype == PV | GEN2 | X3 | MPPT8
    assert hub.seriesnumber == firmware
    assert hub.read_addresses == [3001, 209, 23, 9]
    sensor_keys = {description.key for description in SENSOR_TYPES if plugin.matchInverterWithMask(invertertype, description.allowedtypes)}
    for mppt in range(1, 9):
        for measurement in ("voltage", "current", "power"):
            assert f"pv_{measurement}_{mppt}" in sensor_keys
    assert "pv_voltage_9" not in sensor_keys
    assert "pv_voltage_10" not in sensor_keys


@pytest.mark.asyncio
async def test_spa_serial_register_is_checked_after_unknown_identifiers() -> None:
    hub = GrowattHub(
        {
            3001: "NOTAMODEL1",
            209: "ALSOUNKNWN",
            23: "WPDBN4200S",
            9: "RH1.0 ZCAA",
        }
    )

    invertertype = await growatt_plugin.async_determineInverterType(hub, CONFIG)

    assert invertertype == AC | GEN3 | X1
    assert hub.seriesnumber == "WPDBN4200S"
    assert hub.read_addresses == [3001, 209, 23]


@pytest.mark.asyncio
async def test_spa_firmware_is_used_when_serial_is_unavailable() -> None:
    hub = GrowattHub(
        {
            3001: "NOTAMODEL1",
            209: None,
            23: None,
            9: "RH1.0 ZCAA",
        }
    )

    invertertype = await growatt_plugin.async_determineInverterType(hub, CONFIG)

    assert invertertype == AC | GEN3 | X1
    assert hub.seriesnumber == "RH1.0 ZCAA"
    assert hub.read_addresses == [3001, 209, 23, 9]


@pytest.mark.asyncio
async def test_known_serial_still_stops_detection_at_first_register() -> None:
    hub = GrowattHub(
        {
            3001: "XTD1234567",
            209: "NOTREAD001",
            23: "NOTREAD002",
            9: "NOTREAD003",
        }
    )

    invertertype = await growatt_plugin.async_determineInverterType(hub, CONFIG)

    assert invertertype == PV | GEN4 | X1
    assert hub.seriesnumber == "XTD1234567"
    assert hub.read_addresses == [3001]


@pytest.mark.asyncio
async def test_known_secondary_serial_is_not_blocked_by_unknown_primary_value() -> None:
    hub = GrowattHub(
        {
            3001: "NOTAMODEL1",
            209: "HJU1234567",
        }
    )

    invertertype = await growatt_plugin.async_determineInverterType(hub, CONFIG)

    assert invertertype == HYBRID | GEN4 | X1
    assert hub.seriesnumber == "HJU1234567"
    assert hub.read_addresses == [3001, 209]


@pytest.mark.asyncio
async def test_existing_firmware_fallback_is_preserved_without_probe_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.solax_modbus.plugin_growatt")
    hub = GrowattHub(
        {
            9: "GH1.0 ZAAa",
        }
    )

    invertertype = await growatt_plugin.async_determineInverterType(hub, CONFIG)

    assert invertertype == PV | GEN4 | X1
    assert hub.seriesnumber == "GH1.0 ZAAa"
    assert hub.read_addresses == [3001, 209, 23, 9]
    assert "no inverter identifier at 0x17; other address may succeed" in caplog.text
    assert not [
        record for record in caplog.records if record.name == "custom_components.solax_modbus.plugin_growatt" and record.levelno >= logging.WARNING
    ]


@pytest.mark.parametrize("address, prefix", [(3001, key) for key in SERIAL_PREFIX_TYPES] + [(9, key) for key in FIRMWARE_PREFIX_TYPES])
@pytest.mark.asyncio
async def test_vpp_and_no_vpp_are_mutially_exclusive(address: int, prefix: str) -> None:
    hub = GrowattHub(
        {
            address: prefix,
        }
    )

    config = dict(CONFIG)
    config["read_vpp"] = True
    invertertype = await growatt_plugin.async_determineInverterType(hub, config)

    has_no_vpp = invertertype & NO_VPP != 0
    has_vpp = invertertype & VPP != 0
    assert has_vpp != has_no_vpp


@pytest.mark.parametrize("address, prefix", [(3001, key) for key in SERIAL_PREFIX_TYPES] + [(9, key) for key in FIRMWARE_PREFIX_TYPES])
@pytest.mark.parametrize("read_vpp", [True, False])
@pytest.mark.asyncio
async def test_vpp_flag_controlled_by_config(address: int, prefix: str, read_vpp: bool) -> None:
    hub = GrowattHub(
        {
            address: prefix,
        }
    )

    config = dict(CONFIG)
    config["read_vpp"] = read_vpp
    invertertype = await growatt_plugin.async_determineInverterType(hub, config)

    has_no_vpp = invertertype & NO_VPP != 0
    has_vpp = invertertype & VPP != 0
    assert has_no_vpp or (has_vpp == read_vpp)


@pytest.mark.parametrize("inverter_type", list(SERIAL_PREFIX_TYPES.values()) + list(FIRMWARE_PREFIX_TYPES.values()))
async def test_vpp_not_supported_by_spf(inverter_type: int) -> None:
    if inverter_type & SPF:
        assert inverter_type & NO_VPP
