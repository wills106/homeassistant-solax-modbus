"""Regression tests for the HA 2026.12 ``DeviceInfo`` dataclass deprecations.

HA 2026.12 turned ``DeviceInfo`` from a TypedDict into a dataclass. Reading,
setting or listing it like a mapping (``info["key"]``, ``info.get()``,
``info.keys()``) logs a deprecation warning and stops working in HA 2027.12.0.

``_DataclassDeviceInfo`` mimics the new type: unset fields hold a sentinel,
``as_dict()`` returns the set fields, and every mapping method raises so any
deprecated access fails the test. A plain dict stands in for older HA, where
``DeviceInfo`` is a TypedDict.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
from homeassistant.helpers.device_registry import DeviceInfo, DeviceRegistry

from custom_components.solax_modbus import SolaXModbusHub
from custom_components.solax_modbus import device_registry_lookup as lookup
from custom_components.solax_modbus.energy_dashboard import create_energy_dashboard_device_info

_UNSET: Any = object()


@dataclass(slots=True, kw_only=True)
class _DataclassDeviceInfo:
    identifiers: Any = _UNSET
    name: Any = _UNSET
    manufacturer: Any = _UNSET
    model: Any = _UNSET
    configuration_url: Any = _UNSET
    via_device: Any = _UNSET
    via_device_id: Any = _UNSET

    def as_dict(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in self.__dataclass_fields__ if getattr(self, key) is not _UNSET}

    def _deprecated(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("deprecated DeviceInfo mapping access")

    __getitem__ = __setitem__ = __contains__ = get = keys = _deprecated


class _FakeDevice:
    id = "parent-device-id"


class _FakeRegistry:
    def __init__(self, device: _FakeDevice | None) -> None:
        self._device = device

    def async_get_device_by_identifier(self, identifier: tuple[str, str, str], config_entry_id: str) -> _FakeDevice | None:
        return self._device


PARENT = ("solax_modbus", "My Hub", "inverter")


def _group_key(device_info: Any) -> str:
    hub = cast(SolaXModbusHub, SimpleNamespace(_name="My Hub"))
    return SolaXModbusHub.device_group_key(hub, cast(DeviceInfo, device_info))


def test_device_group_key_reads_dataclass_identifiers() -> None:
    info = _DataclassDeviceInfo(identifiers={("other", "x", "y"), ("solax_modbus", "My Hub", "inverter")})
    assert _group_key(info) == "My Hub_inverter"


def test_device_group_key_reads_dict_identifiers() -> None:
    assert _group_key({"identifiers": {("solax_modbus", "My Hub", "battery")}}) == "My Hub_battery"


@pytest.mark.parametrize("info", [_DataclassDeviceInfo(name="no identifiers"), {"name": "no identifiers"}, {"identifiers": None}])
def test_device_group_key_missing_identifiers(info: Any) -> None:
    assert _group_key(info) == ""


def test_device_group_key_rejects_non_device_info() -> None:
    assert _group_key(42) == ""


@pytest.mark.parametrize(
    ("device", "supports", "expected"),
    [
        (_FakeDevice(), True, {"via_device_id": "parent-device-id"}),
        (None, True, {"via_device": PARENT}),
        (_FakeDevice(), False, {"via_device": PARENT}),
    ],
)
def test_link_parent_device(monkeypatch: pytest.MonkeyPatch, device: _FakeDevice | None, supports: bool, expected: dict[str, Any]) -> None:
    monkeypatch.setattr(lookup, "_SUPPORTS_VIA_DEVICE_ID", supports)
    registry = cast(DeviceRegistry, _FakeRegistry(device))

    dataclass_info = _DataclassDeviceInfo(name="Battery")
    lookup.link_parent_device(cast(dict[str, Any], dataclass_info), registry, PARENT, "entry-1")
    assert dataclass_info.as_dict() == {"name": "Battery", **expected}

    dict_info: dict[str, Any] = {"name": "Battery"}
    lookup.link_parent_device(dict_info, registry, PARENT, "entry-1")
    assert dict_info == {"name": "Battery", **expected}


def test_energy_dashboard_device_info_without_hass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.solax_modbus.energy_dashboard.DeviceInfo", _DataclassDeviceInfo)
    hub = SimpleNamespace(_name="My Hub")
    info = cast(Any, create_energy_dashboard_device_info(hub))
    assert info.via_device == ("solax_modbus", "My Hub", "inverter")
