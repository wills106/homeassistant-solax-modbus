import glob
import importlib
import ipaddress
import logging
import re
from collections.abc import Mapping
from types import ModuleType
from typing import Any, cast

import voluptuous as vol
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    MAJOR_VERSION,
    MINOR_VERSION,
)
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    selector,
)
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaCommonFlowHandler,
    SchemaConfigFlowHandler,
    SchemaFlowError,
    SchemaFlowFormStep,
    SchemaFlowMenuStep,
)

from .connection import (
    effective_entry_config,
    matching_config_entries,
)
from .const import (
    CONF_AUTOREPEAT_INPUT_GRACE,
    CONF_BAUDRATE,
    CONF_CORE_HUB,
    CONF_ENERGY_DASHBOARD_DEVICE,
    CONF_INTERFACE,
    CONF_INVERTER_NAME_SUFFIX,
    CONF_INVERTER_POWER_KW,
    CONF_MODBUS_ADDR,
    CONF_MODBUS_REQUEST_SUMMARY_INTERVAL,
    CONF_MODBUS_REQUEST_SUMMARY_RETRIES_ONLY,
    CONF_PLUGIN,
    CONF_READ_BATTERY,
    CONF_READ_DATAHUB,
    CONF_READ_DCB,
    CONF_READ_EMS,
    CONF_READ_EPS,
    CONF_READ_GEN,
    CONF_READ_PM,
    CONF_READ_SETTINGS,
    CONF_READ_VPP,
    CONF_SCAN_INTERVAL_FAST,
    CONF_SCAN_INTERVAL_MEDIUM,
    CONF_SERIAL_PORT,
    CONF_TCP_TYPE,
    CONF_TIME_OUT,
    DEFAULT_AUTOREPEAT_INPUT_GRACE,
    DEFAULT_BAUDRATE,
    DEFAULT_ENERGY_DASHBOARD_DEVICE,
    # PLUGIN_PATH_OLDSTYLE,
    DEFAULT_INVERTER_NAME_SUFFIX,
    DEFAULT_INVERTER_POWER_KW,
    DEFAULT_MODBUS_ADDR,
    DEFAULT_MODBUS_REQUEST_SUMMARY_INTERVAL,
    DEFAULT_MODBUS_REQUEST_SUMMARY_RETRIES_ONLY,
    DEFAULT_NAME,
    DEFAULT_PLUGIN,
    DEFAULT_PORT,
    DEFAULT_READ_BATTERY,
    DEFAULT_READ_DATAHUB,
    DEFAULT_READ_DCB,
    DEFAULT_READ_EMS,
    DEFAULT_READ_EPS,
    DEFAULT_READ_GEN,
    DEFAULT_READ_PM,
    DEFAULT_READ_SETTINGS,
    DEFAULT_READ_VPP,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SERIAL_PORT,
    DEFAULT_TCP_TYPE,
    DEFAULT_TIME_OUT,
    DOMAIN,
    PLUGIN_PATH,
)
from .core_modbus import supports_core_units

_LOGGER = logging.getLogger(__name__)

# ############################# plugin aux functions #################################################

"""
glob_plugin = {}

def setPlugin(instancename, plugin):
    global glob_plugin
    glob_plugin[instancename] = plugin

def getPlugin(instancename):
    return glob_plugin.get(instancename) """


def getPluginName(plugin_path: str) -> str:
    """Extract plugin name from plugin path."""
    return plugin_path[len(PLUGIN_PATH) - 4 : -3]


def _normalized_hub_name(name: str) -> str:
    """Normalize a hub name for uniqueness checks."""
    return name.strip().casefold()


def _configured_hub_names(handler: SchemaCommonFlowHandler) -> set[str]:
    """Return normalized hub names already configured for this integration."""
    names: set[str] = set()
    for entry in handler.parent_handler.hass.config_entries.async_entries(DOMAIN):
        name = entry.options.get(CONF_NAME) or entry.data.get(CONF_NAME)
        if isinstance(name, str):
            names.add(_normalized_hub_name(name))
    return names


# ####################################################################################################

BAUDRATES = [
    selector.SelectOptionDict(value="9600", label="9600"),
    selector.SelectOptionDict(value="14400", label="14400"),
    selector.SelectOptionDict(value="19200", label="19200"),
    selector.SelectOptionDict(value="38400", label="38400"),
    selector.SelectOptionDict(value="56000", label="56000"),
    selector.SelectOptionDict(value="57600", label="57600"),
    selector.SelectOptionDict(value="115200", label="115200"),
]

TCP_TYPES = [
    selector.SelectOptionDict(value="tcp", label="Modbus TCP"),
    selector.SelectOptionDict(value="rtu", label="Modbus RTU over TCP"),
    selector.SelectOptionDict(value="ascii", label="Modbus ASCII over TCP"),
]

PLUGINS = [selector.SelectOptionDict(value=getPluginName(i), label=getPluginName(i)) for i in glob.glob(PLUGIN_PATH)]


INTERFACES = [
    selector.SelectOptionDict(value="core_tcp" if supports_core_units() else "tcp", label="TCP / Ethernet"),
    selector.SelectOptionDict(value="core_serial" if supports_core_units() else "serial", label="Serial"),
]

LEGACY_INTERFACE = selector.SelectOptionDict(value="core", label="Hass core Hub (legacy YAML; API removed in HA 2027.10)")

# Removed - using boolean checkbox instead

CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
        vol.Required(CONF_INTERFACE, default="core_tcp" if supports_core_units() else "tcp"): selector.SelectSelector(
            selector.SelectSelectorConfig(options=INTERFACES),
        ),
        vol.Required(CONF_MODBUS_ADDR, default=DEFAULT_MODBUS_ADDR): int,
        vol.Required(CONF_PLUGIN, default=DEFAULT_PLUGIN): selector.SelectSelector(
            selector.SelectSelectorConfig(options=PLUGINS),
        ),
        vol.Required(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_SCAN_INTERVAL_MEDIUM, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_SCAN_INTERVAL_FAST, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_INVERTER_NAME_SUFFIX, description={"suggested_value": DEFAULT_INVERTER_NAME_SUFFIX}): str,
        vol.Optional(CONF_INVERTER_POWER_KW, default=DEFAULT_INVERTER_POWER_KW): cv.positive_int,
        vol.Optional(CONF_ENERGY_DASHBOARD_DEVICE, default=DEFAULT_ENERGY_DASHBOARD_DEVICE): bool,
        vol.Optional(CONF_READ_EPS, default=DEFAULT_READ_EPS): bool,
        vol.Optional(CONF_READ_DCB, default=DEFAULT_READ_DCB): bool,
        vol.Optional(CONF_READ_GEN, default=DEFAULT_READ_GEN): bool,
        vol.Optional(CONF_READ_PM, default=DEFAULT_READ_PM): bool,
        vol.Optional(CONF_READ_VPP, default=DEFAULT_READ_VPP): bool,
        vol.Optional(CONF_READ_EMS, default=DEFAULT_READ_EMS): bool,
        vol.Optional(CONF_READ_DATAHUB, default=DEFAULT_READ_DATAHUB): bool,
        vol.Optional(CONF_READ_SETTINGS, default=DEFAULT_READ_SETTINGS): bool,
        vol.Optional(CONF_TIME_OUT, default=DEFAULT_TIME_OUT): int,
        vol.Optional(CONF_MODBUS_REQUEST_SUMMARY_INTERVAL, default=DEFAULT_MODBUS_REQUEST_SUMMARY_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=0)
        ),
        vol.Optional(CONF_MODBUS_REQUEST_SUMMARY_RETRIES_ONLY, default=DEFAULT_MODBUS_REQUEST_SUMMARY_RETRIES_ONLY): bool,
        vol.Optional(CONF_AUTOREPEAT_INPUT_GRACE, default=DEFAULT_AUTOREPEAT_INPUT_GRACE): cv.positive_int,
    }
)

OPTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_INTERFACE, default="core_tcp" if supports_core_units() else "tcp"): selector.SelectSelector(
            selector.SelectSelectorConfig(options=INTERFACES),
        ),
        vol.Required(CONF_MODBUS_ADDR, default=DEFAULT_MODBUS_ADDR): int,
        vol.Required(CONF_PLUGIN, default=DEFAULT_PLUGIN): selector.SelectSelector(
            selector.SelectSelectorConfig(options=PLUGINS),
        ),
        vol.Required(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_SCAN_INTERVAL_MEDIUM, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_SCAN_INTERVAL_FAST, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_INVERTER_NAME_SUFFIX): str,
        vol.Optional(CONF_INVERTER_POWER_KW, default=DEFAULT_INVERTER_POWER_KW): cv.positive_int,
        vol.Optional(CONF_ENERGY_DASHBOARD_DEVICE, default=DEFAULT_ENERGY_DASHBOARD_DEVICE): bool,
        vol.Optional(CONF_READ_EPS, default=DEFAULT_READ_EPS): bool,
        vol.Optional(CONF_READ_DCB, default=DEFAULT_READ_DCB): bool,
        vol.Optional(CONF_READ_GEN, default=DEFAULT_READ_GEN): bool,
        vol.Optional(CONF_READ_PM, default=DEFAULT_READ_PM): bool,
        vol.Optional(CONF_READ_VPP, default=DEFAULT_READ_VPP): bool,
        vol.Optional(CONF_READ_EMS, default=DEFAULT_READ_EMS): bool,
        vol.Optional(CONF_READ_DATAHUB, default=DEFAULT_READ_DATAHUB): bool,
        vol.Optional(CONF_READ_SETTINGS, default=DEFAULT_READ_SETTINGS): bool,
        vol.Optional(CONF_TIME_OUT, default=DEFAULT_TIME_OUT): int,
        vol.Optional(CONF_MODBUS_REQUEST_SUMMARY_INTERVAL, default=DEFAULT_MODBUS_REQUEST_SUMMARY_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=0)
        ),
        vol.Optional(CONF_MODBUS_REQUEST_SUMMARY_RETRIES_ONLY, default=DEFAULT_MODBUS_REQUEST_SUMMARY_RETRIES_ONLY): bool,
        vol.Optional(CONF_AUTOREPEAT_INPUT_GRACE, default=DEFAULT_AUTOREPEAT_INPUT_GRACE): cv.positive_int,
    }
)

SERIAL_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_SERIAL_PORT, default=DEFAULT_SERIAL_PORT): (
            selector.SerialPortSelector() if hasattr(selector, "SerialPortSelector") else str
        ),
        vol.Optional(CONF_BAUDRATE, default=DEFAULT_BAUDRATE): selector.SelectSelector(
            selector.SelectSelectorConfig(options=BAUDRATES),
        ),
    }
)

CORE_SERIAL_SCHEMA = SERIAL_SCHEMA.extend(
    {
        vol.Optional("parity", default="N"): selector.SelectSelector(selector.SelectSelectorConfig(options=["N", "E", "O"])),
        vol.Optional("bytesize", default=8): vol.In((7, 8)),
        vol.Optional("stopbits", default=1): vol.In((1, 2)),
        vol.Optional("method", default="rtu"): selector.SelectSelector(selector.SelectSelectorConfig(options=["rtu", "ascii"])),
    }
)

TCP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional("message_wait_milliseconds", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=1000)),
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_TCP_TYPE, default=DEFAULT_TCP_TYPE): selector.SelectSelector(
            selector.SelectSelectorConfig(options=TCP_TYPES),
        ),
    }
)

CORE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CORE_HUB): str,
        # vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        # vol.Required(CONF_TCP_TYPE, default=DEFAULT_TCP_TYPE): selector.SelectSelector(selector.SelectSelectorConfig(options=TCP_TYPES), ),
    }
)

BATTERY_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_READ_BATTERY, default=DEFAULT_READ_BATTERY): bool,
    }
)


async def _validate_base(handler: SchemaCommonFlowHandler, user_input: dict[str, Any]) -> dict[str, Any]:
    await _validate_interface(handler, user_input)
    _LOGGER.info("validating base: %s", user_input)
    """Validate config."""
    user_input[CONF_INTERFACE]
    user_input[CONF_MODBUS_ADDR]
    name = user_input[CONF_NAME]
    pluginconf_name = user_input[CONF_PLUGIN]

    # convert old style to new style plugin name here - Remove later after a breaking upgrade
    if pluginconf_name.startswith("custom_components") or pluginconf_name.startswith("/config") or pluginconf_name.startswith("plugin_"):
        newpluginname = pluginconf_name.split("plugin_", 1)[1][:-3]  # getPluginName(pluginconf_name)
        _LOGGER.warning("converting old style plugin name %s to new style: %s ", pluginconf_name, newpluginname)
        user_input[CONF_PLUGIN] = newpluginname
        pluginconf_name = newpluginname
    # end of conversion

    _LOGGER.info("validating base config for %s: pre: %s", name, user_input)
    # if getPlugin(name) or ((name == DEFAULT_NAME) and (pluginconf_name != DEFAULT_PLUGIN)):
    if (name == DEFAULT_NAME) and (pluginconf_name != DEFAULT_PLUGIN):
        _LOGGER.warning("instance name %s already defined or default name for non-default inverter", name)
        user_input[CONF_NAME] = user_input[CONF_PLUGIN]  # getPluginName(user_input[CONF_PLUGIN])
        raise SchemaFlowError("name_already_used")

    normalized_name = _normalized_hub_name(name)
    if normalized_name in _configured_hub_names(handler):
        raise SchemaFlowError("name_already_used")

    return user_input


def _legacy_core_selected(handler: SchemaCommonFlowHandler) -> bool:
    """Only the persisted entry may retain legacy YAML hub access."""
    try:
        entry = getattr(handler.parent_handler, "config_entry", None)
    except ValueError:
        return False
    return entry is not None and effective_entry_config(entry).get(CONF_INTERFACE) == "core"


async def _validate_interface(handler: SchemaCommonFlowHandler, user_input: dict[str, Any]) -> dict[str, Any]:
    """Do not allow a new entry or another interface to opt into legacy access."""
    if user_input.get(CONF_INTERFACE) == "core" and not _legacy_core_selected(handler):
        raise SchemaFlowError("legacy_hub_unavailable")
    return user_input


async def _validate_host(handler: SchemaCommonFlowHandler, user_input: Any) -> Any:
    user_input[CONF_PORT]
    host = user_input[CONF_HOST]
    try:
        if ipaddress.ip_address(host).version in (4, 6):
            pass
    except Exception as e:
        _LOGGER.warning(e, exc_info=True)
        _LOGGER.warning("valid IP address? Trying to validate it in another way")
        disallowed = re.compile(r"[^a-zA-Z\d\-]")
        res = all(x and not disallowed.search(x) for x in host.split("."))
        if not res:
            raise SchemaFlowError("invalid_host") from e
    _LOGGER.info("validating host: returning data: %s", user_input)

    pluginconf_name = handler.options[CONF_PLUGIN]
    plugin = await handler.parent_handler.hass.async_add_executor_job(_load_plugin, pluginconf_name)
    user_input["support-battery"] = plugin.plugin_instance.BATTERY_CONFIG is not None

    return user_input


async def _validate_core_modbus_hub(handler: SchemaCommonFlowHandler, user_input: Any) -> Any:
    hub_name = user_input[CONF_CORE_HUB]
    non_empty = re.compile(r"\w")
    try:
        res = non_empty.search(hub_name)
    except Exception as e:
        raise SchemaFlowError(f"invalid core modbus hub name: '{hub_name}'") from e
    if not res:
        raise SchemaFlowError("core modbus hub name empty")
    return user_input


async def _validate_core_serial(handler: SchemaCommonFlowHandler, user_input: Any) -> Any:
    """Expose supported per-pack configuration for a new shared serial link."""
    plugin = await handler.parent_handler.hass.async_add_executor_job(_load_plugin, handler.options[CONF_PLUGIN])
    user_input["support-battery"] = plugin.plugin_instance.BATTERY_CONFIG is not None
    return user_input


async def _next_step_modbus(user_input: Any) -> str:
    return str(user_input[CONF_INTERFACE])  # either "tcp" or "serial"


async def _next_step_battery(user_input: Any) -> str | None:
    _LOGGER.debug("_next_step_battery: returning data: %s", user_input)
    if user_input.get("support-battery", False):
        return "battery"
    return "duplicate_inverter"


def _current_config_entry_id(handler: SchemaCommonFlowHandler) -> str | None:
    """Return the entry being edited by an options flow."""
    try:
        config_entry = getattr(handler.parent_handler, "config_entry", None)
    except ValueError:
        return None
    if config_entry is None:
        return None
    return str(config_entry.entry_id)


def _duplicate_inverter_entries(handler: SchemaCommonFlowHandler) -> list[Any]:
    """Return other entries configured for the candidate connection."""
    return matching_config_entries(
        handler.parent_handler.hass,
        handler.options,
        exclude_entry_id=_current_config_entry_id(handler),
    )


async def _duplicate_inverter_schema(handler: SchemaCommonFlowHandler) -> vol.Schema | None:
    """Only show the confirmation step when another config entry matches."""
    if not _duplicate_inverter_entries(handler):
        return None
    return vol.Schema({})


ENTITY_TYPE_ATTRIBUTES = ("SENSOR_TYPES", "NUMBER_TYPES", "SELECT_TYPES", "SWITCH_TYPES", "TIME_TYPES", "BUTTON_TYPES")


def _load_plugin(plugin_name: str) -> ModuleType:
    _LOGGER.debug("trying to load plugin - plugin_name: %s", plugin_name)
    plugin = importlib.import_module(f".plugin_{plugin_name}", "custom_components.solax_modbus")
    if not plugin:
        _LOGGER.error("Could not import plugin with name: %s", plugin_name)
    return plugin


async def _safe_load_plugin(handler: SchemaCommonFlowHandler, plugin_name: str | None) -> ModuleType | None:
    if not plugin_name:
        return None
    try:
        plugin = await handler.parent_handler.hass.async_add_executor_job(_load_plugin, plugin_name)
    except Exception:
        return None
    return plugin


def _plugin_uses_feature_flag(plugin: ModuleType, flag_name: str) -> bool:
    """Return whether a plugin declares any entity gated by the named allowedtypes flag."""
    flag = getattr(plugin, flag_name, None)
    if not isinstance(flag, int) or not flag:
        return False
    instance = getattr(plugin, "plugin_instance", plugin)
    for attribute in ENTITY_TYPE_ATTRIBUTES:
        for source in (instance, plugin):
            for description in getattr(source, attribute, None) or []:
                if getattr(description, "allowedtypes", 0) & flag:
                    return True
    return False


def _plugin_supports_energy_dashboard(plugin: ModuleType) -> bool:
    """Return whether a plugin provides Energy Dashboard mappings."""
    instance = getattr(plugin, "plugin_instance", plugin)
    return getattr(instance, "ENERGY_DASHBOARD_MAPPING", None) is not None or getattr(plugin, "ENERGY_DASHBOARD_MAPPING", None) is not None


def _plugin_supports_device_group(plugin: ModuleType, group: str) -> bool:
    """Return whether a plugin declares any entity belonging to a named device group."""
    instance = getattr(plugin, "plugin_instance", plugin)
    for attribute in ("NUMBER_TYPES", "SELECT_TYPES", "SWITCH_TYPES", "TIME_TYPES", "BUTTON_TYPES", "SENSOR_TYPES"):
        for source in (instance, plugin):
            for description in getattr(source, attribute, None) or []:
                if getattr(description, "device_group", None) == group:
                    return True
    return False


async def _option_schema(handler: SchemaCommonFlowHandler) -> vol.Schema:
    """Options schema without the feature switches the selected plugin does not implement."""
    plugin_name = handler.options.get(CONF_PLUGIN)
    plugin = await _safe_load_plugin(handler, plugin_name)
    hidden: set[str] = set()
    if plugin is not None:
        for option, group in ((CONF_READ_DCB, "dry_contact"), (CONF_READ_GEN, "external_generator")):
            if not _plugin_supports_device_group(plugin, group):
                hidden.add(option)
        if not _plugin_supports_energy_dashboard(plugin):
            hidden.add(CONF_ENERGY_DASHBOARD_DEVICE)
        for option, flag_name in ((CONF_READ_EPS, "EPS"), (CONF_READ_PM, "PM"), (CONF_READ_VPP, "VPP")):
            if not _plugin_uses_feature_flag(plugin, flag_name):
                hidden.add(option)
        if not _plugin_supports_device_group(plugin, "ems"):
            hidden.add(CONF_READ_EMS)
        if not _plugin_supports_device_group(plugin, "datahub"):
            hidden.add(CONF_READ_DATAHUB)
        if not _plugin_supports_device_group(plugin, "settings"):
            hidden.add(CONF_READ_SETTINGS)
    schema = {marker: value for marker, value in OPTION_SCHEMA.schema.items() if getattr(marker, "schema", None) not in hidden}
    if _legacy_core_selected(handler):
        interface = next(marker for marker in schema if getattr(marker, "schema", None) == CONF_INTERFACE)
        schema[interface] = selector.SelectSelector(selector.SelectSelectorConfig(options=[*INTERFACES, LEGACY_INTERFACE]))
    return vol.Schema(schema)


if (MAJOR_VERSION >= 2023) or ((MAJOR_VERSION == 2022) and (MINOR_VERSION >= 12)):  # type: ignore[comparison-overlap]  # backward compat
    _LOGGER.info("detected HA core version %s %s", MAJOR_VERSION, MINOR_VERSION)
    CONFIG_FLOW: dict[str, SchemaFlowFormStep | SchemaFlowMenuStep] = {
        "user": SchemaFlowFormStep(CONFIG_SCHEMA, validate_user_input=_validate_base, next_step=_next_step_modbus),
        "serial": SchemaFlowFormStep(SERIAL_SCHEMA, next_step=_next_step_battery),
        "tcp": SchemaFlowFormStep(TCP_SCHEMA, validate_user_input=_validate_host, next_step=_next_step_battery),
        "core": SchemaFlowFormStep(CORE_SCHEMA, validate_user_input=_validate_core_modbus_hub, next_step=_next_step_battery),
        "core_tcp": SchemaFlowFormStep(TCP_SCHEMA, validate_user_input=_validate_host, next_step=_next_step_battery),
        "core_serial": SchemaFlowFormStep(CORE_SERIAL_SCHEMA, validate_user_input=_validate_core_serial, next_step=_next_step_battery),
        "battery": SchemaFlowFormStep(BATTERY_SCHEMA, next_step="duplicate_inverter"),
        "duplicate_inverter": SchemaFlowFormStep(_duplicate_inverter_schema),
    }
    OPTIONS_FLOW: dict[str, SchemaFlowFormStep | SchemaFlowMenuStep] = {
        "init": SchemaFlowFormStep(_option_schema, validate_user_input=_validate_interface, next_step=_next_step_modbus),
        "serial": SchemaFlowFormStep(SERIAL_SCHEMA, next_step=_next_step_battery),
        "tcp": SchemaFlowFormStep(TCP_SCHEMA, validate_user_input=_validate_host, next_step=_next_step_battery),
        "core": SchemaFlowFormStep(CORE_SCHEMA, validate_user_input=_validate_core_modbus_hub, next_step=_next_step_battery),
        "core_tcp": SchemaFlowFormStep(TCP_SCHEMA, validate_user_input=_validate_host, next_step=_next_step_battery),
        "core_serial": SchemaFlowFormStep(CORE_SERIAL_SCHEMA, validate_user_input=_validate_core_serial, next_step=_next_step_battery),
        "battery": SchemaFlowFormStep(BATTERY_SCHEMA, next_step="duplicate_inverter"),
        "duplicate_inverter": SchemaFlowFormStep(_duplicate_inverter_schema),
    }

else:  # for older versions - REMOVE SOON
    _LOGGER.error("detected old HA core version %s %s", MAJOR_VERSION, MINOR_VERSION)


class ConfigFlowHandler(SchemaConfigFlowHandler, domain=DOMAIN):
    # Handle a config or options flow for Utility Meter.

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        return await super().async_step_user(user_input)

    _LOGGER.info("starting configflow - domain = %s", DOMAIN)
    config_flow = CONFIG_FLOW
    options_flow = OPTIONS_FLOW

    def async_config_entry_title(self, options: Mapping[str, Any]) -> str:
        _LOGGER.info("title configflow %s %s: %s", DOMAIN, CONF_NAME, options)
        # Return config entry title
        return cast(str, options[CONF_NAME]) if CONF_NAME in options else ""
