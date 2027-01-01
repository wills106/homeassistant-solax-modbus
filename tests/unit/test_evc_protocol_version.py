from typing import Any

import pytest

from custom_components.solax_modbus.plugin_solax_ev_charger import plugin_instance
from tests.conftest import MockModbusResponse


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prefix", "firmware", "protocol", "expected"),
    [
        ("50207", 608, None, None),
        ("50207", 608, 0, None),
        ("50207", 608, 101, 101),
        ("C107", 118, None, 118),
        ("C311", 700, None, None),  # Gen1 hardware running HAC firmware
    ],
)
async def test_ev_version_gating(mock_hub: Any, prefix: str, firmware: int, protocol: int | None, expected: int | None) -> None:
    serial = prefix.ljust(14, "0").encode()
    mock_hub.configure_read(1, 0x600, 7, MockModbusResponse([int.from_bytes(serial[i : i + 2], "big") for i in range(0, 14, 2)]))
    mock_hub.configure_read(1, 0x25, 1, MockModbusResponse([firmware]))
    mock_hub.configure_read(1, 0x78, 1, MockModbusResponse([protocol or 0], error=protocol is None))

    await plugin_instance.create_hub_instance().async_determineInverterType(mock_hub, {})

    assert mock_hub.modbus_protocol_version == expected
