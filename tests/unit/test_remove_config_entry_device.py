"""Deleting devices from the UI through ``async_remove_config_entry_device``.

A device may only be deleted when none of its entities is currently provided by
the loaded config entry; devices the hub still serves stay protected.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pytest_asyncio
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import DATA_ENTITY_PLATFORM, EntityPlatform
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_test_home_assistant

from custom_components.solax_modbus import async_remove_config_entry_device
from custom_components.solax_modbus.const import DOMAIN, INVERTER_IDENT

HUB = "Sofar-15KTL"


@pytest_asyncio.fixture
async def removal_hass() -> AsyncGenerator[HomeAssistant]:
    """Provide real device and entity registries."""
    async with async_test_home_assistant() as hass:
        try:
            yield hass
        finally:
            await hass.async_stop(force=True)


def add_entry(hass: HomeAssistant, state: ConfigEntryState = ConfigEntryState.LOADED) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, options={"name": HUB}, state=state)
    entry.add_to_hass(hass)
    return entry


def add_device(hass: HomeAssistant, entry: MockConfigEntry, identifier: tuple[str, ...], keys: list[str]) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers=cast(set[tuple[str, str]], {identifier}))
    for key in keys:
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, f"{HUB}_{key}", config_entry=entry, device_id=device.id)
    return device


def serve(hass: HomeAssistant, entry: MockConfigEntry, keys: list[str]) -> None:
    """Register the entities a loaded platform of ``entry`` currently provides."""
    registry = er.async_get(hass)
    entities = {cast(str, registry.async_get_entity_id("sensor", DOMAIN, f"{HUB}_{key}")): object() for key in keys}
    platform = cast(EntityPlatform, SimpleNamespace(config_entry=entry, entities=entities))
    hass.data.setdefault(DATA_ENTITY_PLATFORM, {}).setdefault(DOMAIN, []).append(platform)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "keys", "served", "expected"),
    [
        pytest.param((DOMAIN, HUB), ["battery_capacity_1", "timing_id"], [], True, id="stale_legacy_identifier_device"),
        pytest.param((DOMAIN, HUB, "battery_1"), [], [], True, id="device_without_entities"),
        pytest.param((DOMAIN, HUB, INVERTER_IDENT), ["system_state", "pv_power_3"], ["system_state"], False, id="served_inverter_device"),
        pytest.param((DOMAIN, HUB, "dry_contact"), ["dry_contact_state"], ["dry_contact_state"], False, id="served_group_device"),
    ],
)
async def test_removal_follows_live_entities(
    removal_hass: HomeAssistant, identifier: tuple[str, ...], keys: list[str], served: list[str], expected: bool
) -> None:
    hass = removal_hass
    entry = add_entry(hass)
    device = add_device(hass, entry, identifier, keys)
    serve(hass, entry, served)

    assert await async_remove_config_entry_device(hass, entry, device) is expected


@pytest.mark.asyncio
async def test_entities_served_by_another_entry_do_not_protect_device(removal_hass: HomeAssistant) -> None:
    hass = removal_hass
    entry = add_entry(hass)
    other = add_entry(hass)
    device = add_device(hass, entry, (DOMAIN, HUB), ["battery_capacity_1"])
    serve(hass, other, ["battery_capacity_1"])

    assert await async_remove_config_entry_device(hass, entry, device) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        pytest.param(ConfigEntryState.NOT_LOADED, id="not_loaded"),
        pytest.param(ConfigEntryState.SETUP_RETRY, id="setup_retry"),
    ],
)
async def test_unloaded_entry_rejects_removal(removal_hass: HomeAssistant, state: ConfigEntryState) -> None:
    """Without a running hub nothing tells stale and served devices apart."""
    hass = removal_hass
    entry = add_entry(hass, state)
    device = add_device(hass, entry, (DOMAIN, HUB), ["battery_capacity_1"])

    assert await async_remove_config_entry_device(hass, entry, device) is False


@pytest.mark.asyncio
async def test_removing_stale_device_removes_its_entities(removal_hass: HomeAssistant) -> None:
    hass = removal_hass
    entry = add_entry(hass)
    stale = add_device(hass, entry, (DOMAIN, HUB), ["battery_capacity_1", "timing_id"])
    served = add_device(hass, entry, (DOMAIN, HUB, INVERTER_IDENT), ["system_state"])
    serve(hass, entry, ["system_state"])
    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    assert await async_remove_config_entry_device(hass, entry, stale) is True
    devices.async_remove_device(stale.id)
    await hass.async_block_till_done()

    assert devices.async_get(stale.id) is None
    assert er.async_entries_for_device(entities, stale.id, include_disabled_entities=True) == []
    assert entities.async_get_entity_id("sensor", DOMAIN, f"{HUB}_battery_capacity_1") is None
    assert devices.async_get(served.id) is not None
    assert entities.async_get_entity_id("sensor", DOMAIN, f"{HUB}_system_state") is not None


def test_entry_supports_device_removal() -> None:
    """Home Assistant offers "Delete" only when the integration defines the hook."""
    import custom_components.solax_modbus as integration

    assert callable(cast(Any, integration).async_remove_config_entry_device)
