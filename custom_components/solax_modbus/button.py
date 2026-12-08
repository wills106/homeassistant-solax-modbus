import logging
from time import time
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    BUTTONREPEAT_FIRST,
    CONF_MODBUS_ADDR,
    DEFAULT_MODBUS_ADDR,
    DOMAIN,
    WRITE_MULTI_MODBUS,
    WRITE_MULTISINGLE_MODBUS,
    WRITE_SINGLE_MODBUS,
    BaseModbusButtonEntityDescription,
    autorepeat_set,
    matches_modbus_protocol,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> bool:
    if entry.data:  # old style - remove soon
        hub_name = entry.data[CONF_NAME]
        modbus_addr = entry.data.get(CONF_MODBUS_ADDR, DEFAULT_MODBUS_ADDR)
    else:  # new style
        hub_name = entry.options[CONF_NAME]
        modbus_addr = entry.options.get(CONF_MODBUS_ADDR, DEFAULT_MODBUS_ADDR)
    hub = hass.data[DOMAIN][hub_name]["hub"]

    plugin = hub.plugin
    entities = []
    for button_info in plugin.BUTTON_TYPES:
        if (
            plugin.matchInverterWithMask(hub._invertertype, button_info.allowedtypes, hub.seriesnumber, button_info.blacklist)
            and matches_modbus_protocol(hub, button_info)
            and hub.device_group_enabled(button_info.device_group)
        ):
            device_info = hub.group_device_info(button_info.device_group) if button_info.device_group else hub.device_info
            button = SolaXModbusButton(hub_name, hub, modbus_addr, device_info, button_info)
            entities.append(button)
            if button_info.key == plugin.wakeupButton():
                hub.wakeupButton = button_info
            if button_info.value_function:
                hub.computedEntities[button_info.key] = button_info
            elif button_info.command is None:
                _LOGGER.warning("button without command and without value_function found: %s", button_info.key)

            # register dependency chain
            deplist = button_info.depends_on
            if isinstance(deplist, str):
                deplist = (deplist,)
            if isinstance(
                deplist,
                (
                    list,
                    tuple,
                ),
            ):
                _LOGGER.debug("%s: %s depends on entities %s", hub.name, button_info.key, deplist)
                for dep_on in deplist:  # register inter-sensor dependencies (e.g. for value functions)
                    if dep_on != button_info.key:
                        hub.entity_dependencies.setdefault(dep_on, []).append(button_info.key)  # can be more than one

    async_add_entities(entities)
    _LOGGER.info("hub.wakeuButton: %s", hub.wakeupButton)
    return True


class SolaXModbusButton(ButtonEntity):
    """Representation of an SolaX Modbus button."""

    _attr_has_entity_name = True
    entity_description: BaseModbusButtonEntityDescription

    def __init__(
        self,
        platform_name: str,
        hub: Any,
        modbus_addr: int,
        device_info: DeviceInfo,
        button_info: BaseModbusButtonEntityDescription,
    ) -> None:
        """Initialize the button."""
        self._platform_name = platform_name
        self._hub = hub
        self._modbus_addr = modbus_addr
        self._attr_device_info = device_info
        # self.entity_id = "button." + platform_name + "_" + button_info.key
        self._name = button_info.name
        self._key = button_info.key
        self.button_info = button_info
        self._register = button_info.register
        self._command = button_info.command
        self._attr_icon = button_info.icon
        self.entity_description = button_info
        self._attr_entity_category = button_info.entity_category
        self._write_method = button_info.write_method

    @property
    def name(self) -> str:
        """Return the entity name (description name only — the device name provides context)."""
        return str(self._name or self._key)

    @property
    def unique_id(self) -> str | None:
        identity_key = self.entity_description.unique_id_key or self._key
        return f"{self._platform_name}_{identity_key}"

    async def async_press(self) -> None:
        """Write the button value."""
        if self._write_method == WRITE_MULTISINGLE_MODBUS:
            _LOGGER.info("writing %s button register %s value %s", self._platform_name, self._register, self._command)
            await self._hub.async_write_registers_single(
                unit=self._modbus_addr,
                address=self._register,
                payload=self._command,
                register_data_type=getattr(self.button_info, "register_data_type", None),
            )
        elif self._write_method == WRITE_SINGLE_MODBUS:
            _LOGGER.info("writing %s button register %s value %s", self._platform_name, self._register, self._command)
            await self._hub.async_write_register(
                unit=self._modbus_addr,
                address=self._register,
                payload=self._command,
                register_data_type=getattr(self.button_info, "register_data_type", None),
            )
        elif self._write_method == WRITE_MULTI_MODBUS:
            if self.button_info.autorepeat:
                duration = self._hub.data.get(self.button_info.autorepeat, 0)
                autorepeat_set(self._hub.data, self.button_info.key, time() + duration - 0.5)
            if self.button_info.value_function:
                res = self._hub.compute_autorepeat_payload(BUTTONREPEAT_FIRST, self.button_info)
                if res:
                    if self.button_info.autorepeat:  # different return value structure for autorepeat value function
                        reg = res.get("register", self._register)
                        data = res.get("data", None)
                        action = res.get("action")
                        if not action:
                            _LOGGER.error("autorepeat value function for %s must return dict containing action", self._key)
                        _LOGGER.info("writing %s button register %s value %s", self._platform_name, self._register, res)
                        if action == WRITE_MULTI_MODBUS:
                            await self._hub.async_write_registers_multi(unit=self._modbus_addr, address=reg, payload=data)
                            self._hub.autorepeat_write_succeeded(self._key)
                    else:
                        await self._hub.async_write_registers_multi(unit=self._modbus_addr, address=self._register, payload=res)
