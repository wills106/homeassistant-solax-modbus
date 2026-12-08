import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

import homeassistant.util.dt as dt_util
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, PERCENTAGE, STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .const import (
    CONF_READ_BATTERY,
    DOMAIN,
    INVERTER_IDENT,
    REG_HOLDING,
    REG_INPUT,
    REGISTER_U8H,
    REGISTER_U8L,
    SLEEPMODE_NONE,
    SLEEPMODE_ZERO,
    BaseModbusSensorEntityDescription,
    descriptor_optional_depends,
    is_inputless_computed_sensor,
    matches_modbus_protocol,
)
from .debug import get_debug_setting
from .device_registry_lookup import get_device_by_identifier, link_parent_device

_LOGGER = logging.getLogger(__name__)


COMMUNICATION_SENSOR_TYPES: list[BaseModbusSensorEntityDescription] = [
    BaseModbusSensorEntityDescription(
        name="Communication Health",
        key="communication_health",
        value_function=lambda initval, descr, datadict: datadict.get("communication_health", "Unknown"),
        depends_on=[],
        recompute_each_poll=True,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:heart-pulse",
    ),
    BaseModbusSensorEntityDescription(
        name="Communication Success Rate",
        key="communication_success_rate",
        value_function=lambda initval, descr, datadict: datadict.get("communication_success_rate"),
        depends_on=[],
        recompute_each_poll=True,
        allow_none=True,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:percent-circle-outline",
    ),
    BaseModbusSensorEntityDescription(
        name="Communication Quarantined Registers",
        key="communication_quarantined_registers",
        value_function=lambda initval, descr, datadict: datadict.get("communication_quarantined_registers", 0),
        depends_on=[],
        recompute_each_poll=True,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:shield-alert-outline",
    ),
]

COMMUNICATION_SENSOR_KEYS = {description.key for description in COMMUNICATION_SENSOR_TYPES}


def _energy_dashboard_mapping_attrs(description: Any, hub: Any) -> dict[str, Any]:
    mapping = getattr(description, "_energy_dashboard_mapping", None)
    if not mapping:
        return {"ed_mapping_present": False}
    source_hub = getattr(description, "_energy_dashboard_source_hub", None) or hub
    hub_data = getattr(source_hub, "data", None) or getattr(source_hub, "datadict", {})
    try:
        resolved_source_key = mapping.get_source_key(hub_data)
    except Exception:
        resolved_source_key = None
    return {
        "ed_mapping_present": True,
        "ed_target_key": mapping.target_key,
        "ed_source_key": mapping.source_key,
        "ed_source_key_pm": mapping.source_key_pm,
        "ed_resolved_source_key": resolved_source_key,
        "ed_use_riemann_sum": mapping.use_riemann_sum,
        "ed_needs_aggregation": mapping.needs_aggregation,
        "ed_skip_pm_individuals": mapping.skip_pm_individuals,
        "ed_source_hub": getattr(source_hub, "_name", None),
    }


def empty_input_interval_group_lambda() -> SimpleNamespace:
    """Create empty interval group namespace."""
    return SimpleNamespace(interval=0, device_groups={})


def empty_input_device_group_lambda() -> SimpleNamespace:
    """Create empty device group namespace."""
    return SimpleNamespace(
        holdingRegs={},
        inputRegs={},
        readPreparation=None,
        readFollowUp=None,
    )


def descriptor_unique_id(descriptor: BaseModbusSensorEntityDescription, platform_name: str) -> str:
    identity_key = descriptor.unique_id_key or descriptor.key
    return f"{platform_name}_{identity_key}"


def is_entity_enabled(
    hass: HomeAssistant,
    hub: Any,
    sensor: SensorEntity,
    descriptor: BaseModbusSensorEntityDescription,
    use_default: bool = False,
    platform_name: str | None = None,
) -> bool:
    """Check if entity is enabled in registry."""
    # simple test, more complex counterpart is should_register_be_loaded
    unique_id = sensor.unique_id or descriptor_unique_id(descriptor, platform_name or hub._name)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    if entity_id:
        entity_entry = registry.async_get(entity_id)
        if entity_entry is None:
            _LOGGER.debug("%s: is_entity_enabled: %s has no registry entry, returning False.", hub.name, entity_id)
            return False
        if entity_entry.disabled:
            _LOGGER.debug("%s: is_entity_enabled: %s is disabled, returning False.", hub.name, entity_id)
            return False
        _LOGGER.debug("%s: is_entity_enabled: %s is enabled, returning True.", hub.name, entity_id)
        return True  # Found an enabled entity, no need to check further

    _LOGGER.info("%s: entity %s not found in registry", hub.name, unique_id)
    if use_default:
        _LOGGER.debug(
            "%s: is_entity_enabled: %s not found in registry, returning default %s.",
            hub.name,
            unique_id,
            descriptor.entity_registry_enabled_default,
        )
        return bool(descriptor.entity_registry_enabled_default)
    return False


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> bool:
    if entry.data:
        hub_name = entry.data[CONF_NAME]  # old style - remove soon
    else:
        hub_name = entry.options[CONF_NAME]  # new format
    _LOGGER.info("===== %s: async_setup_entry called =====", hub_name)
    hub = hass.data[DOMAIN][hub_name]["hub"]

    entities: list[SensorEntity] = []
    initial_groups: dict[Any, Any] = {}

    computedRegs: dict[Any, Any] = {}

    plugin = hub.plugin  # getPlugin(hub_name)

    async def readFollowUp(old_data: Any, new_data: Any) -> bool:
        dev_registry = dr.async_get(hass)
        device = get_device_by_identifier(dev_registry, (DOMAIN, hub_name, INVERTER_IDENT), entry.entry_id)
        if device is not None:
            sw_version = plugin.getSoftwareVersion(new_data)
            hw_version = plugin.getHardwareVersion(new_data)

            if sw_version is not None or hw_version is not None:
                dev_registry.async_update_device(device.id, sw_version=sw_version, hw_version=hw_version)
        return True

    # Entity names never carry the inverter suffix — the device name provides that context.
    inverter_name_suffix = ""

    # Check if hub initialization is complete
    if hub.device_info is None:
        _LOGGER.error(
            "%s: sensor setup aborted - hub device_info not initialized. This can happen if hub initialization failed or is still in progress.",
            hub_name,
        )
        return False

    entityToList(
        hub,
        hub_name,
        entities,
        initial_groups,
        computedRegs,
        hub.device_info,
        plugin.SENSOR_TYPES,
        inverter_name_suffix,
        "",
        None,
        readFollowUp,
    )
    for sensor_description in COMMUNICATION_SENSOR_TYPES:
        entityToListSingle(
            hub,
            hub_name,
            entities,
            initial_groups,
            computedRegs,
            hub.device_info,
            sensor_description,
            None,
            None,
        )

    # Energy Dashboard check moved to after rebuild_blocks (see below) so initial_groups are ready for reading

    readBattery = entry.options.get(CONF_READ_BATTERY, False)
    if readBattery and plugin.BATTERY_CONFIG is not None:
        battery_config = plugin.BATTERY_CONFIG
        batt_pack_quantity = await battery_config.get_batt_pack_quantity(hub)
        batt_quantity = await battery_config.get_batt_quantity(hub)
        _LOGGER.info("batt_pack_quantity: %s, batt_quantity: %s", batt_pack_quantity, batt_quantity)

        for batt_nr in range(0, batt_quantity or 1, 1):
            for batt_pack_nr in range(0, batt_pack_quantity, 1):
                if not await battery_config.select_battery(hub, batt_nr, batt_pack_nr):
                    _LOGGER.warning("cannot select batt_nr: %s, batt_pack_nr: %s", batt_nr, batt_pack_nr)
                    continue

                batt_pack_id = f"battery_{batt_nr + 1}_{batt_pack_nr + 1}"
                dev_registry = dr.async_get(hass)
                device = get_device_by_identifier(dev_registry, (DOMAIN, hub_name, batt_pack_id), entry.entry_id)
                if device is not None:
                    _LOGGER.debug("batt pack serial: %s", device.serial_number)
                    await battery_config.init_batt_pack(hub, device.serial_number)

                batt_pack_serial = await battery_config.get_batt_pack_serial(hub, batt_nr, batt_pack_nr)
                if batt_pack_serial is None:
                    _LOGGER.warning("cannot get serial for batt_nr: %s, batt_pack_nr: %s", batt_nr, batt_pack_nr)
                    await battery_config.init_batt_pack_serials(hub)
                    batt_pack_serial = await battery_config.get_batt_pack_serial(hub, batt_nr, batt_pack_nr)
                    if batt_pack_serial is None:
                        continue

                # Battery pack device name = hub name + pack identity (unique per config entry);
                # entity names never repeat it, HA composes the friendly name.
                device_info_battery = DeviceInfo(
                    identifiers=cast(set[tuple[str, str]], {(DOMAIN, hub_name, batt_pack_id)}),
                    name=f"{hub_name} Battery {batt_nr + 1}/{batt_pack_nr + 1}",
                    manufacturer=hub.plugin.plugin_manufacturer,
                    serial_number=batt_pack_serial,
                )
                # Link to the parent inverter (via_device_id on HA 2026.8+, legacy
                # via_device tuple otherwise — decided by API support, not lookup success).
                link_parent_device(
                    cast(dict[str, Any], device_info_battery),
                    dev_registry,
                    (DOMAIN, hub_name, INVERTER_IDENT),
                    entry.entry_id,
                )

                key_prefix = battery_config.battery_sensor_key_prefix.replace("{batt-nr}", str(batt_nr + 1)).replace(
                    "{pack-nr}", str(batt_pack_nr + 1)
                )

                async def readPreparation(
                    old_data: Any, key_prefix: str = key_prefix, batt_nr: int = batt_nr, batt_pack_nr: int = batt_pack_nr
                ) -> Any:
                    if not await battery_config.select_battery(hub, batt_nr, batt_pack_nr):
                        return False
                    return await battery_config.check_battery_on_start(hub, old_data, key_prefix, batt_nr, batt_pack_nr)

                async def readFollowUpBattery(
                    old_data: Any,
                    new_data: Any,
                    key_prefix: str = key_prefix,
                    hub_name: str = hub_name,
                    batt_pack_id: str = batt_pack_id,
                    batt_nr: int = batt_nr,
                    batt_pack_nr: int = batt_pack_nr,
                ) -> bool:
                    dev_registry = dr.async_get(hass)
                    device = get_device_by_identifier(dev_registry, (DOMAIN, hub_name, batt_pack_id), entry.entry_id)
                    if device is not None:
                        batt_pack_model = await battery_config.get_batt_pack_model(hub)
                        batt_pack_sw_version = await battery_config.get_batt_pack_sw_version(hub, new_data, key_prefix)
                    result = await battery_config.check_battery_on_end(hub, old_data, new_data, key_prefix, batt_nr, batt_pack_nr)
                    if not result:
                        return False
                    if device is not None:
                        batt_pack_serial = await battery_config.get_batt_pack_serial(hub, batt_nr, batt_pack_nr)
                        old_serial = device.serial_number
                        dev_registry.async_update_device(
                            device.id, sw_version=batt_pack_sw_version, model=batt_pack_model, serial_number=batt_pack_serial
                        )
                        if old_serial != batt_pack_serial:
                            _LOGGER.warning(
                                "%s: Battery %s / Pack %s: serial number changed from %r to %r; device information updated",
                                hub_name,
                                batt_nr + 1,
                                batt_pack_nr + 1,
                                old_serial,
                                batt_pack_serial,
                            )
                    return True

                entityToList(
                    hub,
                    hub_name,
                    entities,
                    initial_groups,
                    computedRegs,
                    device_info_battery,
                    battery_config.battery_sensor_type,
                    "",  # entity names never carry the pack prefix — the battery device name provides it
                    key_prefix,
                    readPreparation,
                    readFollowUpBattery,
                )

    hub.computedSensors = computedRegs
    async_add_entities(entities)
    # now the groups are available
    hub.rebuild_blocks(initial_groups)  # , computedRegs) # first time call
    _LOGGER.debug("%s: computedRegs: %s", hub.name, hub.computedSensors)

    # Energy Dashboard Virtual Device integration (after rebuild_blocks so initial_groups are ready for reading)
    try:
        from .energy_dashboard import (
            create_energy_dashboard_sensors,
            get_energy_dashboard_coordinator,
            should_create_energy_dashboard_device,
            validate_mapping,
        )
    except Exception as e:
        _LOGGER.error("%s: Failed to import Energy Dashboard module: %s", hub_name, e, exc_info=True)
        # Continue without Energy Dashboard support
    else:
        try:
            plugin_obj = getattr(plugin, "plugin_instance", plugin)
            config = entry.options
            mapping = getattr(plugin_obj, "ENERGY_DASHBOARD_MAPPING", None)
            if mapping is None:
                _LOGGER.debug("%s: ENERGY_DASHBOARD_MAPPING not found (plugin may not support Energy Dashboard)", hub_name)
            elif not validate_mapping(mapping):
                _LOGGER.error("%s: Invalid Energy Dashboard mapping, skipping device creation", hub_name)
            else:
                _LOGGER.info("%s: Energy Dashboard mapping found for plugin: %s", hub_name, mapping.plugin_name)
                coordinator = get_energy_dashboard_coordinator(hass)
                coordinator.register_hub(entry.entry_id, hub)
                dashboard_keys = coordinator.dashboard_entity_keys(hub)
                dashboard_entities: dict[str, Any] = {}
                energy_dashboard_platform_name = f"{hub_name} Energy Dashboard"

                async def async_refresh_energy_dashboard_entities() -> None:
                    should_create = await should_create_energy_dashboard_device(hub, config, hass, _LOGGER, initial_groups)
                    descriptions = (
                        await create_energy_dashboard_sensors(hub, mapping, hass, config) if should_create and hub.device_info is not None else []
                    )
                    desired = {description.key: description for description in descriptions}

                    for key in list(dashboard_keys - desired.keys()):
                        sensor = dashboard_entities.get(key) or hub.sensorEntities.get(key)
                        if sensor is not None and hasattr(sensor, "set_energy_dashboard_active"):
                            sensor.set_energy_dashboard_active(False)
                        hub.computedSensors.pop(key, None)
                        # Drop the entity and its registry entry: a sensor that is no longer
                        # part of the dashboard would otherwise stay behind as unavailable.
                        dashboard_entities.pop(key, None)
                        dashboard_keys.discard(key)
                        hub.sensorEntities.pop(key, None)
                        hub.sensorDescriptions.pop(key, None)
                        if sensor is not None:
                            try:
                                await sensor.async_remove(force_remove=True)
                            except Exception as ex:
                                _LOGGER.debug("%s: cannot remove dashboard entity %s: %s", hub_name, key, ex)
                        try:
                            ent_registry = er.async_get(hass)
                            entity_id = ent_registry.async_get_entity_id("sensor", DOMAIN, f"{energy_dashboard_platform_name}_{key}")
                            if entity_id:
                                ent_registry.async_remove(entity_id)
                        except Exception as ex:
                            _LOGGER.debug("%s: cannot purge dashboard registry entry %s: %s", hub_name, key, ex)

                    new_entities: list[SensorEntity] = []
                    for key, description in desired.items():
                        sensor = dashboard_entities.get(key) or hub.sensorEntities.get(key)
                        if sensor is None:
                            created_entities: list[SensorEntity] = []
                            entityToListSingle(
                                hub,
                                energy_dashboard_platform_name,
                                created_entities,
                                initial_groups,
                                hub.computedSensors,
                                hub.device_info,
                                description,
                                None,
                                readFollowUp,
                            )
                            if not created_entities:
                                continue
                            sensor = created_entities[0]
                            dashboard_entities[key] = sensor
                            dashboard_keys.add(key)
                            new_entities.extend(created_entities)
                        else:
                            dashboard_entities[key] = sensor
                            hub.sensorDescriptions[key] = description
                            sensor.entity_description = description
                            if hasattr(sensor, "_riemann_mapping"):
                                sensor._riemann_mapping = getattr(description, "_riemann_mapping", None)
                                sensor._riemann_data_hub = getattr(description, "_riemann_data_hub", hub)
                                sensor._filter_function = (sensor._riemann_mapping.filter_function if sensor._riemann_mapping else None) or (
                                    lambda value: value
                                )
                            if hasattr(sensor, "_source_key"):
                                sensor._source_key = getattr(description, "_daily_delta_source_key", None)
                            if hasattr(sensor, "set_energy_dashboard_active"):
                                sensor.set_energy_dashboard_active(True)

                        if description.register < 0 and description.value_function and not getattr(description, "_is_riemann_sum_sensor", False):
                            hub.computedSensors[key] = description

                    if new_entities:
                        _LOGGER.info("%s: Registering %s Energy Dashboard entities", hub_name, len(new_entities))
                        entities.extend(new_entities)
                        async_add_entities(new_entities)
                        # New computed entities may require disabled raw sensors.
                        hub.blocks_changed = True

                    for key, description in desired.items():
                        sensor = dashboard_entities.get(key) or hub.sensorEntities.get(key)
                        if description.register < 0 and description.value_function and not getattr(description, "_is_riemann_sum_sensor", False):
                            hub.evaluate_computed_sensor(description, hub.data, force=True)
                        if sensor is not None and getattr(sensor, "hass", None) is not None:
                            sensor.modbus_data_updated()

                if hub.device_info is None:
                    _LOGGER.error("%s: Energy Dashboard setup deferred because hub device_info is not initialized", hub_name)
                await async_refresh_energy_dashboard_entities()
                entry.async_on_unload(
                    coordinator.register_refresh_callback(
                        entry.entry_id,
                        async_refresh_energy_dashboard_entities,
                    )
                )
        except Exception as e:
            _LOGGER.error("%s: Error during Energy Dashboard setup: %s", hub_name, e, exc_info=True)
            # Continue without Energy Dashboard support - don't break the integration

    return True


class SolaXModbusSensor(SensorEntity):
    """Representation of an SolaX Modbus sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        platform_name: str,
        hub: Any,
        device_info: DeviceInfo,
        description: BaseModbusSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self._platform_name = platform_name
        self._attr_device_info = device_info
        self._hub = hub
        # self.entity_id = "sensor." + platform_name + "_" + description.key
        self.entity_description: BaseModbusSensorEntityDescription = description
        self._energy_dashboard_active = True
        self._computed_available = True
        self._cancel_computed_expiry: Any = None
        self._attr_extra_state_attributes = _energy_dashboard_mapping_attrs(self.entity_description, self._hub)
        scale = description.scale
        if description.native_unit_of_measurement is not None:
            # If we have a unit of measuremed, determine whether a suggested display precision
            # should be provided
            if description.suggested_display_precision is not None:
                # Directly set to value provided by description
                self._attr_suggested_display_precision = description.suggested_display_precision
            elif isinstance(scale, (int, float)) and not isinstance(scale, bool) and scale > 0:
                # Display exactly the resolution the value carries: what the scale can express
                # (0.01 -> 2 decimals, 0.1 -> 1, unscaled -> integer), capped by the rounding
                # actually applied to the state. Without this the frontend picks its own
                # precision, hiding real decimals or padding integers with a fake ".0".
                expressible = 0 if scale >= 1 else math.ceil(-math.log10(scale))
                self._attr_suggested_display_precision = min(expressible, description.rounding)
        elif isinstance(scale, dict) and all(isinstance(opt, str) for opt in scale.values()):
            # If the sensor has a set of distinct string options as reported by its value
            # function being a dict, then inform HA of the available options.
            # Only apply ENUM when there is no unit of measurement — a unit implies
            # a numeric value and HA rejects the combination of a unit with a
            # non-numeric device class (e.g. Growatt eps_set_voltage in V).
            self._attr_options = list(scale.values())
            self._attr_device_class = SensorDeviceClass.ENUM

    @callback
    def set_energy_dashboard_active(self, active: bool) -> None:
        """Change dashboard availability without deleting its registry entry."""
        if self._energy_dashboard_active == active:
            return
        self._energy_dashboard_active = active
        if active:
            self._energy_dashboard_reactivated()
        if self.hass is not None:
            self.async_write_ha_state()

    def _energy_dashboard_reactivated(self) -> None:
        """Reset subclass state after a period without dashboard updates."""

    def _register_hub_sensor_entity(self) -> None:
        # Only called from async_added_to_hass so disabled entities never enter sensorEntities.
        self._hub.sensorEntities[self.entity_description.key] = self
        self._hub.sensorDescriptions[self.entity_description.key] = self.entity_description

    def _unregister_hub_sensor_entity(self) -> None:
        if self._hub.sensorEntities.get(self.entity_description.key) is self:
            self._hub.sensorEntities.pop(self.entity_description.key, None)

    async def async_added_to_hass(self) -> None:
        """Register callbacks."""
        self._register_hub_sensor_entity()
        # Skip hub registration for computed/internal sensors (those without modbus registers)
        # These sensors don't participate in the polling cycle
        if self.entity_description.register < 0:
            if (
                self.entity_description.value_function
                and self._energy_dashboard_active
                and self.entity_description.key not in COMMUNICATION_SENSOR_KEYS
            ):
                self._hub.computedSensors[self.entity_description.key] = self.entity_description
            return
        await self._hub.async_add_solax_modbus_sensor(self)

    async def async_will_remove_from_hass(self) -> None:
        if self._cancel_computed_expiry is not None:
            self._cancel_computed_expiry()
            self._cancel_computed_expiry = None
        if self.entity_description.register >= 0 or getattr(self.entity_description, "_is_riemann_sum_sensor", False):
            await self._hub.async_remove_solax_modbus_sensor(self)
        if self.entity_description.register < 0 and not getattr(self.entity_description, "_is_riemann_sum_sensor", False):
            self._hub.computedSensors.pop(self.entity_description.key, None)
        self._unregister_hub_sensor_entity()

    @callback
    def modbus_data_updated(self) -> None:
        if not self._energy_dashboard_active:
            return
        description = self.entity_description
        if (
            description.register < 0
            and description.value_function
            and description.key not in COMMUNICATION_SENSOR_KEYS
            and not getattr(description, "_is_riemann_sum_sensor", False)
        ):
            if self._cancel_computed_expiry is not None:
                self._cancel_computed_expiry()
                self._cancel_computed_expiry = None
            if is_inputless_computed_sensor(description):
                # Configuration/local context has no measured input to expire.
                self._computed_available = True
            else:
                remaining_age = self._hub.computed_sensor_remaining_age(description)
                self._computed_available = remaining_age > 0
                # Only accepted computations publish this callback. A failed poll
                # cannot renew the lease; a timer also handles complete poll silence.
                self._cancel_computed_expiry = async_call_later(self.hass, remaining_age, self._expire_computed)
        self._attr_extra_state_attributes = _energy_dashboard_mapping_attrs(self.entity_description, self._hub)
        self.async_write_ha_state()

    @callback
    def _expire_computed(self, _now: Any) -> None:
        self._cancel_computed_expiry = None
        self._computed_available = False
        self.async_write_ha_state()

    @callback
    def _update_state(self) -> None:  # never called ?????
        _LOGGER.info("update_state %s : %s", self.entity_description.key, self._hub.data.get(self.entity_description.key, "None"))
        if self.entity_description.key in self._hub.data:
            self._state = self._hub.data[self.entity_description.key]

    @property
    def name(self) -> str:
        """Return the entity name (description name only — the device name provides context)."""
        return str(self.entity_description.name or self.entity_description.key)

    @property
    def unique_id(self) -> str | None:
        return descriptor_unique_id(self.entity_description, self._platform_name)

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if self.entity_description.fault_bits is not None:
            value = self._fault_raw_value()
            if value is None:
                return None
            count = value.bit_count()
            return f"{count} active fault{'s' if count != 1 else ''}" if count else "Normal"
        if self.entity_description.key in self._hub.data:
            return self._hub.data[self.entity_description.key]
            # try:    val = self._hub.data[self.entity_description.key] *self.entity_description.read_scale # a bit ugly as we might multiply strings or other types with 1
            # except: val = self._hub.data[self.entity_description.key] # not a number
            # return val
        return None

    @property
    def available(self) -> bool:
        """Return whether the dashboard currently exposes this entity."""
        if self.entity_description._energy_dashboard_source_hubs and self.native_value is None:
            return False
        return self._energy_dashboard_active and self._computed_available and super().available

    @property
    def should_poll(self) -> bool:
        """Data is delivered by the hub."""
        return False

    def _fault_raw_value(self) -> int | None:
        """Never report a missing or invalid fault word as a healthy inverter."""
        value = self._hub.data.get(self.entity_description.key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(self._attr_extra_state_attributes)
        fault_bits = self.entity_description.fault_bits
        if fault_bits is not None:
            value = self._fault_raw_value()
            attrs["raw_value"] = value
            attrs["active_errors"] = (
                [fault_bits.get(bit, f"Unknown bit {bit}") for bit in range(value.bit_length()) if value & (1 << bit)] if value is not None else None
            )
        if self.entity_description.key == "communication_health":
            attrs.update(self._hub.communication_health_attributes())
        elif self.entity_description.key == "communication_quarantined_registers":
            attrs.update(self._hub.communication_quarantine_attributes())
        return attrs


@dataclass
class RiemannExtraStoredData(ExtraStoredData):
    """Persist the integral even when HA exposes an unavailable state."""

    energy: float | None
    last_reset_date: str

    def as_dict(self) -> dict[str, Any]:
        return {"energy": self.energy, "last_reset_date": self.last_reset_date}


class RiemannSumEnergySensor(SolaXModbusSensor, RestoreEntity):
    """Energy sensor that calculates cumulative energy using Riemann sum integration."""

    def __init__(
        self,
        platform_name: str,
        hub: Any,
        device_info: DeviceInfo,
        description: BaseModbusSensorEntityDescription,
    ) -> None:
        """Initialize the Riemann sum energy sensor."""
        super().__init__(platform_name, hub, device_info, description)

        # Get Riemann sum mapping from description
        riemann_mapping = getattr(description, "_riemann_mapping", None)
        if riemann_mapping is None:
            _LOGGER.error("%s: Riemann sum sensor %s missing mapping", platform_name, description.key)

        self._riemann_mapping = riemann_mapping
        self._filter_function = (riemann_mapping.filter_function if riemann_mapping else None) or (lambda v: v)
        self._last_power_value: float | None = None
        self._last_update_time: float | None = None
        self._last_source_deadline: float | None = None
        self._minimum_source_time: float | None = None
        self._total_energy: float = 0.0  # kWh
        self._has_valid_total = False
        self._last_source_key: str | None = None
        self._last_source_hub: Any = None
        self._last_reset_date: date = dt_util.now().date()
        self._attr_extra_state_attributes = self._riemann_extra_attrs()

    def _energy_dashboard_reactivated(self) -> None:
        """Avoid integrating the time while the dashboard entity was inactive."""
        self._reset_power_interval(time.monotonic())

    def _reset_power_interval(self, minimum_source_time: float) -> None:
        """A cached observation preceding a gap cannot start the next interval."""
        self._last_power_value = None
        self._last_update_time = None
        self._last_source_deadline = None
        self._last_source_key = None
        self._last_source_hub = None
        self._minimum_source_time = minimum_source_time

    @callback
    def _expire_computed(self, _now: Any) -> None:
        """Preserve the total but never integrate across a missing-data gap."""
        self._energy_dashboard_reactivated()
        super()._expire_computed(_now)

    def _riemann_extra_attrs(self) -> dict[str, Any]:
        attrs = _energy_dashboard_mapping_attrs(self.entity_description, self._hub)
        if self._last_reset_date:
            attrs["last_reset_date"] = self._last_reset_date.isoformat()
        return attrs

    @property
    def extra_restore_state_data(self) -> RiemannExtraStoredData:
        """Use restore data: ordinary HA attributes are omitted when unavailable."""
        return RiemannExtraStoredData(self._total_energy if self._has_valid_total else None, self._last_reset_date.isoformat())

    async def async_added_to_hass(self) -> None:
        """Register callbacks and restore state."""
        last_state = await self.async_get_last_state()
        extra_data = await self.async_get_last_extra_data()
        restored = extra_data.as_dict() if extra_data is not None else {}
        restored_total = restored.get("energy")
        reset_date = restored.get("last_reset_date")
        # Backward compatibility with totals saved before extra restore data.
        if not restored and last_state is not None:
            if last_state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                restored_total = last_state.state
            legacy_attrs: dict[str, Any] = dict(last_state.attributes or {})
            reset_date = legacy_attrs.get("last_reset_date")
        if restored_total is not None:
            try:
                if isinstance(restored_total, bool):
                    raise ValueError("Boolean restored energy")
                self._total_energy = float(restored_total)
                if not math.isfinite(self._total_energy):
                    raise ValueError("Non-finite restored energy")
                self._has_valid_total = True
                _LOGGER.debug("%s: Restored Riemann sum state for %s: %s kWh", self._platform_name, self.entity_description.key, self._total_energy)
            except (ValueError, TypeError) as e:
                self._total_energy = 0.0
                _LOGGER.debug("%s: Could not restore Riemann sum state for %s: %s", self._platform_name, self.entity_description.key, e)
        if reset_date:
            try:
                self._last_reset_date = date.fromisoformat(reset_date)
            except (TypeError, ValueError):
                self._last_reset_date = dt_util.now().date()
        self._attr_extra_state_attributes = self._riemann_extra_attrs()

        hub_name = getattr(self._hub, "_name", None)
        if hub_name and get_debug_setting(
            hub_name,
            "reset_riemann_sums_on_restart",
            self._hub.config,
            self._hub._hass,
            default=False,
        ):
            _LOGGER.warning("%s: reset_riemann_sums_on_restart enabled for %s - resetting daily total", hub_name, self.entity_description.key)
            self._total_energy = 0.0
            self._has_valid_total = True
            self._last_reset_date = dt_util.now().date()
            self._last_power_value = None
            self._last_update_time = None
            from .energy_dashboard import RIEMANN_ROUND_DIGITS

            self._hub.data[self.entity_description.key] = round(self._total_energy, RIEMANN_ROUND_DIGITS)
            self._attr_extra_state_attributes = self._riemann_extra_attrs()
            self.async_write_ha_state()

        # Register with hub
        self._register_hub_sensor_entity()
        await self._hub.async_add_solax_modbus_sensor(self)

    @callback
    def modbus_data_updated(self) -> None:
        """Calculate energy when data is updated."""
        if not self._energy_dashboard_active or self._riemann_mapping is None:
            return
        from .energy_dashboard import RIEMANN_ROUND_DIGITS

        # Use the source hub's accepted observations, not its retained cache.
        data_hub = getattr(self.entity_description, "_riemann_data_hub", None) or self._hub
        sample = data_hub._dashboard_source_sample(self._riemann_mapping, {}, set(), require_source_sample=True)
        if sample is None:
            self._invalidate_power_sample()
            return
        current_time, source_data = sample
        source_key = self._riemann_mapping.get_source_key(source_data)
        current_power = source_data.get(source_key)
        if not isinstance(current_power, (int, float)) or isinstance(current_power, bool) or not math.isfinite(current_power):
            self._invalidate_power_sample()
            return
        try:
            filtered_power = self._filter_function(current_power)
        except (ValueError, TypeError, ArithmeticError):
            self._invalidate_power_sample()
            return
        if not isinstance(filtered_power, (int, float)) or isinstance(filtered_power, bool) or not math.isfinite(filtered_power):
            self._invalidate_power_sample()
            return
        max_age = data_hub.computed_sensor_max_age(SimpleNamespace(key=None, depends_on=[source_key]))
        observation = data_hub._accepted_input_sample(source_key, include_pending=False)
        deadline = observation.deadline if observation is not None else current_time + max_age
        topology = data_hub._accepted_input_sample("parallel_setting", include_pending=False) if self._riemann_mapping.source_key_pm else None
        if topology is not None:
            deadline = min(deadline, topology.deadline)
        minimum_source_time = None
        if self._last_source_hub is not None and self._last_source_hub is not data_hub:
            minimum_source_time = time.monotonic()
        elif self._last_source_hub is not None and self._last_source_key != source_key:
            minimum_source_time = topology.timestamp if topology is not None else current_time
        if self._last_source_deadline is not None and time.monotonic() >= self._last_source_deadline:
            minimum_source_time = max(minimum_source_time or self._last_source_deadline, self._last_source_deadline)
        if minimum_source_time is not None:
            self._reset_power_interval(minimum_source_time)
        if self._minimum_source_time is not None and current_time < self._minimum_source_time:
            minimum_source_time = self._minimum_source_time
            self._invalidate_power_sample()
            self._minimum_source_time = minimum_source_time
            return
        # Topology refreshes and unrelated polls are not new power observations.
        duplicate = self._last_update_time is not None and current_time <= self._last_update_time
        if deadline != self._last_source_deadline or not self._computed_available:
            if self._cancel_computed_expiry is not None:
                self._cancel_computed_expiry()
            self._cancel_computed_expiry = async_call_later(self.hass, max(0.0, deadline - time.monotonic()), self._expire_computed)
        self._last_source_key = source_key
        self._last_source_hub = data_hub
        self._last_source_deadline = deadline
        self._computed_available = True
        self._has_valid_total = True
        if duplicate:
            return
        current_date = dt_util.now().date()

        # Reset daily totals at midnight (local time)
        if self._last_reset_date is None or current_date != self._last_reset_date:
            self._total_energy = 0.0
            self._last_reset_date = current_date
            self._last_power_value = filtered_power
            self._last_update_time = current_time
            self._hub.data[self.entity_description.key] = round(self._total_energy, RIEMANN_ROUND_DIGITS)
            self._attr_extra_state_attributes = self._riemann_extra_attrs()
            self.async_write_ha_state()
            return

        # Calculate energy increment if we have previous value
        if self._last_power_value is not None and self._last_update_time is not None:
            # Trapezoidal integration: ΔE = (P_prev + P_curr) / 2 * Δt / 3600 / 1000
            # P in W, Δt in seconds, result in kWh
            delta_time = current_time - self._last_update_time
            if delta_time > 0:
                avg_power = (self._last_power_value + filtered_power) / 2.0
                energy_increment = (avg_power * delta_time) / 3600.0 / 1000.0  # Convert to kWh
                self._total_energy += energy_increment

        # Update stored values
        self._last_power_value = filtered_power
        self._last_update_time = current_time

        # Round result and store in hub.data (so native_value property works)
        self._hub.data[self.entity_description.key] = round(self._total_energy, RIEMANN_ROUND_DIGITS)
        self._attr_extra_state_attributes = self._riemann_extra_attrs()

        # Update state
        self.async_write_ha_state()

    def _invalidate_power_sample(self) -> None:
        """Cancel the lease and break the integration interval on invalid input."""
        if self._cancel_computed_expiry is not None:
            self._cancel_computed_expiry()
        self._expire_computed(None)

    @property
    def native_value(self) -> float | None:
        """Return the calculated energy value."""
        from .energy_dashboard import RIEMANN_ROUND_DIGITS

        # Value is stored in hub.data by modbus_data_updated
        if self.entity_description.key in self._hub.data:
            value = self._hub.data[self.entity_description.key]
            return float(value) if value is not None else None
        return round(self._total_energy, RIEMANN_ROUND_DIGITS) if self._has_valid_total else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attr_extra_state_attributes or {}


class DailyDeltaEnergySensor(SolaXModbusSensor, RestoreEntity):
    """Daily energy sensor calculated from a cumulative total register."""

    def __init__(
        self,
        platform_name: str,
        hub: Any,
        device_info: DeviceInfo,
        description: BaseModbusSensorEntityDescription,
    ) -> None:
        """Initialize the daily delta energy sensor."""
        super().__init__(platform_name, hub, device_info, description)
        self._source_key: str | None = getattr(description, "_daily_delta_source_key", None)
        self._baseline: float | None = None
        self._last_total: float | None = None
        self._last_reset_date: date = dt_util.now().date()
        self._attr_extra_state_attributes = self._daily_delta_extra_attrs()

    def _daily_delta_extra_attrs(self) -> dict[str, Any]:
        attrs = _energy_dashboard_mapping_attrs(self.entity_description, self._hub)
        attrs["daily_delta_source_key"] = self._source_key
        attrs["last_reset_date"] = self._last_reset_date.isoformat()
        if self._baseline is not None:
            attrs["daily_delta_baseline"] = self._baseline
        if self._last_total is not None:
            attrs["daily_delta_last_total"] = self._last_total
        return attrs

    async def async_added_to_hass(self) -> None:
        """Register callbacks and restore the daily baseline."""
        if last_state := await self.async_get_last_state():
            attrs: dict[str, Any] = last_state.attributes or {}
            reset_date = attrs.get("last_reset_date")
            baseline = attrs.get("daily_delta_baseline")
            last_total = attrs.get("daily_delta_last_total")
            try:
                if reset_date:
                    self._last_reset_date = date.fromisoformat(reset_date)
            except (TypeError, ValueError):
                self._last_reset_date = dt_util.now().date()
            try:
                if baseline is not None:
                    self._baseline = float(baseline)
                if last_total is not None:
                    self._last_total = float(last_total)
            except (TypeError, ValueError):
                self._baseline = None
                self._last_total = None
            if last_state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                try:
                    self._hub.data[self.entity_description.key] = float(last_state.state)
                except (TypeError, ValueError):
                    pass

        self._register_hub_sensor_entity()
        if self.entity_description.value_function and self._energy_dashboard_active:
            self._hub.computedSensors[self.entity_description.key] = self.entity_description

    async def async_will_remove_from_hass(self) -> None:
        self._hub.computedSensors.pop(self.entity_description.key, None)
        self._unregister_hub_sensor_entity()

    @callback
    def modbus_data_updated(self) -> None:
        """Calculate today's delta from the cumulative total register."""
        if not self._energy_dashboard_active or not self._source_key:
            return

        total = self._hub.data.get(self._source_key)
        if total is None:
            return

        try:
            current_total = float(total)
        except (TypeError, ValueError):
            return

        current_date = dt_util.now().date()
        if self._last_reset_date != current_date or self._baseline is None:
            self._last_reset_date = current_date
            self._baseline = current_total

        daily_delta = current_total - self._baseline
        if daily_delta < 0:
            self._baseline = current_total
            daily_delta = 0.0

        self._last_total = current_total
        rounded = round(daily_delta, getattr(self.entity_description, "rounding", 3) or 3)
        self._hub.data[self.entity_description.key] = rounded
        self._attr_extra_state_attributes = self._daily_delta_extra_attrs()
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        """Return the calculated daily energy value."""
        if self.entity_description.key in self._hub.data:
            value = self._hub.data[self.entity_description.key]
            return float(value) if value is not None else None
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attr_extra_state_attributes or {}


def entityToList(
    hub: Any,
    hub_name: str,
    entities: list[SensorEntity],
    groups: dict[Any, Any],
    computedRegs: dict[Any, Any],
    device_info: DeviceInfo,
    sensor_types: list[BaseModbusSensorEntityDescription],
    name_prefix: str,
    key_prefix: str,
    readPreparation: Any,
    readFollowUp: Any,
) -> None:  # noqa: D103
    for sensor_description in sensor_types:
        if hub.plugin.matchInverterWithMask(
            hub._invertertype, sensor_description.allowedtypes, hub.seriesnumber, sensor_description.blacklist
        ) and matches_modbus_protocol(hub, sensor_description):
            # apply scale exceptions early
            if sensor_description.value_series is not None:
                for serie_value in range(sensor_description.value_series):
                    newdescr = sensor_description
                    if isinstance(newdescr.name, str):
                        newdescr = replace(newdescr, name=name_prefix + newdescr.name.replace("{}", str(serie_value + 1)))
                    if isinstance(newdescr.key, str):
                        newdescr = replace(newdescr, key=key_prefix + newdescr.key.replace("{}", str(serie_value + 1)))
                    if isinstance(sensor_description.register, int):
                        newdescr = replace(newdescr, register=sensor_description.register + serie_value)
                    entityToListSingle(
                        hub,
                        hub_name,
                        entities,
                        groups,
                        computedRegs,
                        device_info,
                        newdescr,
                        readPreparation,
                        readFollowUp,
                    )
            else:
                newdescr = sensor_description
                try:
                    if isinstance(newdescr.name, str):
                        newdescr = replace(newdescr, name=name_prefix + newdescr.name)
                except Exception:
                    pass

                if isinstance(newdescr.key, str):
                    newdescr = replace(newdescr, key=key_prefix + newdescr.key)
                entityToListSingle(hub, hub_name, entities, groups, computedRegs, device_info, newdescr, readPreparation, readFollowUp)


def entityToListSingle(
    hub: Any,
    hub_name: str,
    entities: list[SensorEntity],
    groups: dict[Any, Any],
    computedRegs: dict[Any, Any],
    device_info: DeviceInfo,
    newdescr: BaseModbusSensorEntityDescription,
    readPreparation: Any,
    readFollowUp: Any,
) -> None:  # noqa: D103
    if newdescr.read_scale_exceptions:
        for (
            prefix,
            value,
        ) in newdescr.read_scale_exceptions:
            if hub.seriesnumber.startswith(prefix):
                newdescr = replace(newdescr, read_scale=value)

    # Check if this sensor has custom Energy Dashboard device info
    if hasattr(newdescr, "_energy_dashboard_device_info") and newdescr._energy_dashboard_device_info is not None:
        device_info = newdescr._energy_dashboard_device_info
    elif getattr(newdescr, "device_group", None):
        device_info = hub.group_device_info(newdescr.device_group)

    # Check if this is a Riemann sum sensor
    sensor: SensorEntity
    if getattr(newdescr, "_is_riemann_sum_sensor", False):
        sensor = RiemannSumEnergySensor(
            hub_name,
            hub,
            device_info,
            newdescr,
        )
    elif getattr(newdescr, "_is_daily_delta_sensor", False):
        sensor = DailyDeltaEnergySensor(
            hub_name,
            hub,
            device_info,
            newdescr,
        )
    else:
        sensor = SolaXModbusSensor(
            hub_name,
            hub,
            device_info,
            newdescr,
        )

    hub.sensorDescriptions[newdescr.key] = newdescr
    # register dependency chain
    dependency_groups: list[Any] = [newdescr.depends_on or [], descriptor_optional_depends(newdescr) or []]
    dependency_groups.extend(newdescr.depends_on_any or [])
    deplist = list(dict.fromkeys(dep_on for group in dependency_groups for dep_on in ([group] if isinstance(group, str) else group)))
    if deplist:
        _LOGGER.debug("%s: %s depends on entities %s", hub.name, newdescr.key, deplist)
        for dep_on in deplist:  # register inter-sensor dependencies (e.g. for value functions)
            if dep_on != newdescr.key:
                hub.entity_dependencies.setdefault(dep_on, []).append(newdescr.key)  # can be more than one
    # internal sensors are only used for polling values for selects, etc
    if not getattr(newdescr, "internal", None):
        entities.append(sensor)
    if newdescr.sleepmode == SLEEPMODE_NONE:
        hub.sleepnone.append(newdescr.key)
    if newdescr.sleepmode == SLEEPMODE_ZERO:
        hub.sleepzero.append(newdescr.key)
    if newdescr.register < 0:  # entity without modbus address
        if newdescr.value_function and newdescr.internal:
            computedRegs[newdescr.key] = newdescr
        elif not newdescr.value_function and is_entity_enabled(hub._hass, hub, sensor, newdescr, use_default=True, platform_name=hub_name):
            _LOGGER.warning("%s: entity without modbus register address and without value_function found: %s", hub_name, newdescr.key)
    else:
        # target group
        interval_group = groups.setdefault(hub.scan_group(sensor), empty_input_interval_group_lambda())
        device_group_key = hub.device_group_key(device_info)
        device_group = interval_group.device_groups.setdefault(device_group_key, empty_input_device_group_lambda())
        holdingRegs = device_group.holdingRegs
        inputRegs = device_group.inputRegs
        device_group.readPreparation = readPreparation
        device_group.readFollowUp = readFollowUp

        if newdescr.register_type == REG_HOLDING:
            if newdescr.register in holdingRegs:  # duplicate or 2 bytes in one register ?
                if newdescr.register_data_type in (
                    REGISTER_U8H,
                    REGISTER_U8L,
                ) and holdingRegs[newdescr.register].register_data_type in (
                    REGISTER_U8H,
                    REGISTER_U8L,
                ):
                    first = holdingRegs[newdescr.register]
                    holdingRegs[newdescr.register] = {first.register_data_type: first, newdescr.register_data_type: newdescr}
                else:
                    # Allow duplicate BMS registers (0x9000-0x9FFF): dynamically
                    # switched via BMS_Inquire per battery string (issue #1815)
                    if not (0x9000 <= newdescr.register <= 0x9FFF):
                        _LOGGER.warning("%s: holding register already used: 0x%x %s", hub_name, newdescr.register, newdescr.key)
            else:
                holdingRegs[newdescr.register] = newdescr
        elif newdescr.register_type == REG_INPUT:
            if newdescr.register in inputRegs:  # duplicate or 2 bytes in one register ?
                first = inputRegs[newdescr.register]
                inputRegs[newdescr.register] = {first.register_data_type: first, newdescr.register_data_type: newdescr}
                _LOGGER.warning("%s: input register already declared: 0x%x %s", hub_name, newdescr.register, newdescr.key)
            else:
                inputRegs[newdescr.register] = newdescr
        else:
            _LOGGER.warning("%s: entity declaration without register_type found: %s", hub_name, newdescr.key)
