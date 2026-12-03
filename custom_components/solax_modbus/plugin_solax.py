import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from time import time
from typing import Any

from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    UnitOfApparentPower,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory  # type: ignore[attr-defined]  # HA stubs incomplete

from custom_components.solax_modbus.const import (
    BUTTONREPEAT_FIRST,
    BUTTONREPEAT_POST,
    CONF_READ_EPS,
    CONF_READ_PM,
    DEFAULT_READ_EPS,
    DEFAULT_READ_PM,
    REG_HOLDING,
    REG_INPUT,
    REGISTER_S16,
    REGISTER_S32,
    REGISTER_STR,
    REGISTER_U8H,
    REGISTER_U8L,
    REGISTER_U16,
    REGISTER_U32,
    REGISTER_WORDS,
    SCAN_GROUP_AUTO,
    SCAN_GROUP_DEFAULT,
    SCAN_GROUP_FAST,
    SCAN_GROUP_MEDIUM,
    SLEEPMODE_LASTAWAKE,
    SLEEPMODE_NONE,
    TIME_OPTIONS,
    TIME_OPTIONS_GEN4,
    TIME_OPTIONS_SEPARATE_REGISTERS,
    WRITE_DATA_LOCAL,
    WRITE_MULTI_MODBUS,
    WRITE_SINGLE_MODBUS,
    BaseModbusButtonEntityDescription,
    BaseModbusNumberEntityDescription,
    BaseModbusSelectEntityDescription,
    BaseModbusSensorEntityDescription,
    BaseModbusSwitchEntityDescription,
    BaseModbusTimeEntityDescription,
    UnitOfReactivePower,
    autorepeat_remaining,
    autorepeat_stop,
    plugin_base,
    scale_function_clamp_positive,
    value_function_disable_enable,
    value_function_enable_disable,
    value_function_gain_offset,
    value_function_gen4time,
    value_function_gen23time,
    value_function_grid_export,
    value_function_grid_import,
    value_function_pv_power_total,
    value_function_rtc,
    value_function_sync_rtc,
    value_str_default,
)

from .pymodbus_compat import DataType, convert_from_registers
from .solax_faults import (
    GEN2_X1_CHARGER_FAULTS,
    GEN2_X1_INVERTER_FAULTS,
    GEN2_X1_MANAGER_FAULTS,
    GEN3_MANAGER_FAULTS,
    GEN3_X1_INVERTER_FAULTS,
    GEN3_X3_INVERTER_FAULTS,
    GEN4_MANAGER_FAULTS,
    GEN4_X1_INVERTER_FAULTS,
    GEN4_X3_ESS_INVERTER_FAULTS,
    GEN4_X3_ESS_MANAGER_FAULTS,
    GEN4_X3_INVERTER_FAULTS,
)

_LOGGER = logging.getLogger(__name__)


""" ============================================================================================
bitmasks  definitions to characterize inverters, ogranized by group
these bitmasks are used in entitydeclarations to determine to which inverters the entity applies
within a group, the bits in an entitydeclaration will be interpreted as OR
between groups, an AND condition is applied, so all gruoups must match.
An empty group (group without active flags) evaluates to True.
example: GEN3 | GEN4 | GEN5 | X1 | X3 | EPS
means:  any inverter of type (GEN3 or GEN4 | GEN5) and (X1 or X3) and (EPS)
An entity can be declared multiple times (with different bitmasks) if the parameters are different for each inverter type
"""

GEN = 0x0001  # base generation for MIC, PV, AC
GEN2 = 0x0002
GEN3 = 0x0004
GEN4 = 0x0008
GEN5 = 0x0010
GEN6 = 0x0020  # Hybrid X1-VAST & X3-Hybrid-G4 Pro
ALL_GEN_GROUP = GEN | GEN2 | GEN3 | GEN4 | GEN5 | GEN6

X1 = 0x0100
X3 = 0x0200
ALL_X_GROUP = X1 | X3

PV = 0x0400  # Needs further work on PV Only Inverters
AC = 0x0800
HYBRID = 0x1000
MIC = 0x2000
MAX = 0x4000
FIT = AC | HYBRID  # X1-FIT: AC-coupled hardware but uses Hybrid register layout for some GEN3 registers
ALL_TYPE_GROUP = PV | AC | HYBRID | MIC | MAX

EPS = 0x8000
ALL_EPS_GROUP = EPS

DCB = 0x10000  # dry contact box - gen4
ALL_DCB_GROUP = DCB

PM = 0x20000
ALL_PM_GROUP = PM

MPPT3 = 0x40000
MPPT4 = 0x80000
MPPT5 = 0x100000
MPPT6 = 0x200000
MPPT8 = 0x400000
MPPT10 = 0x800000
ALL_MPPT_GROUP = MPPT3 | MPPT4 | MPPT5 | MPPT6 | MPPT8 | MPPT10

ALLDEFAULT = 0  # should be equivalent to AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | X1 | X3

# ============================================================================
# Plugin-Level Register Validation
# ============================================================================


def _validation_cache(datadict: dict[str, Any], key: str) -> dict[str, Any]:
    """Return a per-hub cache stored inside the hub data dict."""
    cache = datadict.get("_validation_cache")
    if not isinstance(cache, dict):
        cache = {}
        datadict["_validation_cache"] = cache
    scoped = cache.get(key)
    if not isinstance(scoped, dict):
        scoped = {}
        cache[key] = scoped
    return scoped


def validate_register_data(descr: Any, value: Any, datadict: dict[str, Any]) -> Any:
    """Validate register values for corruption.

    - PM U32 sensors: detect 0xFFFFFF00 overflow pattern and use last known value.
    - battery_capacity: treat zero SoC as invalid and use last known value.
    """
    pm_last_known_values = _validation_cache(datadict, "pm_last_known_values")
    soc_last_known_values = _validation_cache(datadict, "soc_last_known_values")

    if descr.key == "battery_capacity":
        try:
            soc_value = float(value) if value is not None else None
        except (TypeError, ValueError):
            soc_value = None

        if soc_value is not None and soc_value == 0:
            last_value = soc_last_known_values.get(descr.key)
            if last_value is not None and last_value > 5:
                # Only treat zero as invalid when a real SoC was seen before.
                _LOGGER.warning("SoC zero reading for %s -> using last: %s%%", descr.key, last_value)
                return last_value
            return value

        if soc_value is not None and soc_value > 0:
            soc_last_known_values[descr.key] = value

    # PM U32 sensors only (filter by key prefix)
    if descr.key.startswith("pm_") and descr.register_data_type == REGISTER_U32:
        # Handle None from core errors
        if value is None:
            last_value = pm_last_known_values.get(descr.key, 0)
            _LOGGER.warning("PM sensor %s received None -> using last: %sW", descr.key, last_value)
            return last_value

        # Handle U32 overflow pattern
        if value >= 0xFFFFFF00:
            last_value = pm_last_known_values.get(descr.key)
            if last_value is None:
                _LOGGER.debug("PM U32 overflow %s: 0x%08X -> no previously known value. Setting to 0.", descr.key, value)
                return 0
            _LOGGER.debug("PM U32 overflow %s: 0x%08X -> keeping last value: %s", descr.key, value, last_value)
            return last_value

        # Store valid values for future use
        pm_last_known_values[descr.key] = value

    return value


# ======================= end of bitmask handling code =============================================

SENSOR_TYPES: Sequence["SolaXModbusSensorEntityDescription"] = []

# ====================== find inverter type and details ===========================================


async def async_read_serialnr(hub: Any, address: int) -> str | None:
    res = None
    inverter_data = None
    try:
        inverter_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=address, count=7)
        if inverter_data is not None and not inverter_data.isError():
            # Decode 7 registers (14 bytes) as string using clientless compat helper
            raw = convert_from_registers(inverter_data.registers[0:7], DataType.STRING, "big")  # type: ignore[attr-defined]  # DataType enum dynamic
            res = raw.decode("ascii", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
            if address == 0x300:
                # Some devices report swapped bytes; preserve the existing swap workaround
                if res and not res.startswith(("M", "X")):
                    ba = bytearray(res, "ascii")
                    ba[0::2], ba[1::2] = ba[1::2], ba[0::2]
                    res = str(ba, "ascii")
                    hub.seriesnumber = res
            hub.seriesnumber = res
    except Exception:
        _LOGGER.warning("%s: attempt to read serialnumber failed at 0x%x data: %s", hub.name, address, inverter_data, exc_info=True)
    if not res:
        _LOGGER.warning("%s: reading serial number from address 0x%x failed; other address may succeed", hub.name, address)
    _LOGGER.info("Read %s 0x%x serial number: %s", hub.name, address, res)
    return res


def _ensure_hub_data(hub: Any) -> dict[str, Any]:
    """Return hub.data, creating it for lightweight test hubs."""
    data = getattr(hub, "data", None)
    if not isinstance(data, dict):
        data = {}
        hub.data = data
    return data


async def async_read_modbus_protocol_version(hub: Any) -> int:
    """Read the Modbus protocol document version used for register-map gating."""
    data = _ensure_hub_data(hub)
    version = 0
    inverter_data = None
    try:
        inverter_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=0x82, count=1)
        if inverter_data is not None and not inverter_data.isError():
            version = int(inverter_data.registers[0])
    except Exception:
        _LOGGER.debug("%s: attempt to read Modbus protocol version failed data: %s", hub.name, inverter_data, exc_info=True)

    if 0 < version < 1000:
        hub.modbus_protocol_version = version
        data["modbus_protocol_version"] = version
        _LOGGER.info("%s: Modbus protocol document version detected: %s", hub.name, version)
        return version

    hub.modbus_protocol_version = None
    data.pop("modbus_protocol_version", None)
    _LOGGER.debug("%s: Modbus protocol document version unavailable", hub.name)
    return 0


async def async_read_inverter_firmware_info(hub: Any) -> int:
    """Read early firmware metadata used for device info and protocol-specific register maps."""
    data = _ensure_hub_data(hub)
    version = 0
    inverter_data = None
    try:
        # 0x7D..0x84 are legacy-safe firmware registers. Do not include 0x7B/0x7C here:
        # older maps may not expose the full-version registers and could reject the whole block.
        inverter_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=0x7D, count=8)
        if inverter_data is not None and not inverter_data.isError():
            registers = inverter_data.registers
            data["firmware_dsp_minor"] = int(registers[0])
            data["firmware_DSP_hardware_version"] = int(registers[1])
            data["firmware_dsp_major"] = int(registers[2])
            data["firmware_arm_major"] = int(registers[3])
            version = int(registers[5])
            data["firmware_arm_minor"] = int(registers[6])
            data["bootloader_version"] = int(registers[7])
    except Exception:
        _LOGGER.debug("%s: attempt to read inverter firmware info failed data: %s", hub.name, inverter_data, exc_info=True)

    if 0 < version < 1000:
        hub.modbus_protocol_version = version
        data["modbus_protocol_version"] = version
        _LOGGER.info("%s: Modbus protocol document version detected: %s", hub.name, version)
    else:
        hub.modbus_protocol_version = None
        data.pop("modbus_protocol_version", None)
        data.pop("firmware_dsp", None)
        data.pop("firmware_arm", None)
        _LOGGER.debug("%s: Modbus protocol document version unavailable", hub.name)
        return 0

    if version >= 100:
        full_version_data = None
        try:
            full_version_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=0x7B, count=2)
            if full_version_data is not None and not full_version_data.isError():
                data["firmware_dsp"] = int(full_version_data.registers[0])
                data["firmware_arm"] = int(full_version_data.registers[1])
        except Exception:
            _LOGGER.debug("%s: attempt to read full firmware version failed data: %s", hub.name, full_version_data, exc_info=True)
    else:
        data.pop("firmware_dsp", None)
        data.pop("firmware_arm", None)

    return version


# =================================================================================================


@dataclass(kw_only=True, frozen=True)
class SolaxModbusButtonEntityDescription(BaseModbusButtonEntityDescription):
    allowedtypes: int = ALLDEFAULT  # maybe 0x0000 (nothing) is a better default choice


@dataclass(kw_only=True, frozen=True)
class SolaxModbusNumberEntityDescription(BaseModbusNumberEntityDescription):
    allowedtypes: int = ALLDEFAULT  # maybe 0x0000 (nothing) is a better default choice


@dataclass(kw_only=True, frozen=True)
class SolaxModbusSelectEntityDescription(BaseModbusSelectEntityDescription):
    allowedtypes: int = ALLDEFAULT  # maybe 0x0000 (nothing) is a better default choice


@dataclass(kw_only=True, frozen=True)
class SolaXModbusSensorEntityDescription(BaseModbusSensorEntityDescription):
    allowedtypes: int = ALLDEFAULT  # maybe 0x0000 (nothing) is a better default choice
    order32: str | None = None  # optional per-sensor 32-bit word order override
    register_data_type: str = REGISTER_U16
    register_type: int = REG_HOLDING


@dataclass(kw_only=True, frozen=True)
class SolaXModbusSwitchEntityDescription(BaseModbusSwitchEntityDescription):
    allowedtypes: int = ALLDEFAULT  # maybe 0x0000 (nothing) is a better default choice


@dataclass(kw_only=True, frozen=True)
class SolaXModbusTimeEntityDescription(BaseModbusTimeEntityDescription):
    allowedtypes: int = ALLDEFAULT  # maybe 0x0000 (nothing) is a better default choice
    register_data_type: str = REGISTER_U16
    register_type: int = REG_HOLDING


# ====================================== Computed value functions  =================================================


DIRECT_VPP_PARAMETER_MODES: dict[str, tuple[int, ...]] = {
    "remote_control_target_set_type_direct": (1, 2, 3, 4, 5, 6, 7),
    "remotecontrol_active_power_direct": (1,),
    "remotecontrol_reactive_power_direct": (1,),
    "remotecontrol_duration_direct": (1,),
    "remotecontrol_target_soc_direct": (3,),
    "remotecontrol_target_energy_direct": (2,),
    "remotecontrol_charge_discharge_power_direct": (2, 3),
    "remotecontrol_timeout_direct": (1, 2, 3, 4, 5, 6, 7),
    "remotecontrol_push_mode_power_direct": (4,),
    "power_control_mode_target_set_type_direct": (8, 9),
    "remotecontrol_pv_power_limit_direct": (8, 9),
    "remotecontrol_push_mode_power_8_9_direct": (8, 9),
    "remotecontrol_duration_8_direct": (8,),
    "remotecontrol_target_soc_9_direct": (9,),
    "remotecontrol_timeout_8_9_direct": (8, 9),
}


def _direct_vpp_descriptions() -> dict[str, BaseModbusNumberEntityDescription | BaseModbusSelectEntityDescription]:
    descriptions: dict[str, BaseModbusNumberEntityDescription | BaseModbusSelectEntityDescription] = {
        description.key: description for description in NUMBER_TYPES if description.key in DIRECT_VPP_PARAMETER_MODES
    }
    descriptions.update((description.key, description) for description in SELECT_TYPES if description.key in DIRECT_VPP_PARAMETER_MODES)
    return descriptions


def build_direct_vpp_command(mode: int, data: dict[str, Any], *, allow_defaults: bool = True) -> tuple[int, list[tuple[str, int]]]:
    """Build one complete direct VPP command, without starting an autorepeat loop.

    SolaX requires FC16 over 0x7C..0x88 for modes 1..3 and 0x7C..0x8A
    for modes 4..7, with unused fields zeroed. Modes 8/9 use 0xA0..0xA7.
    https://kb.solaxpower.com/fr/solution/detail/828080819a0a88fa019a0a941afc01e7
    """
    if mode not in range(10):
        raise HomeAssistantError(f"Unsupported direct VPP mode: {mode}")
    if mode == 0:
        # Disable through ModbusPowerControl, including when exiting mode 8/9.
        # Do not require configured targets just to stop remote control.
        return 0x7C, [(REGISTER_U16, 0)] * 13

    descriptions = _direct_vpp_descriptions()

    def value(key: str) -> int:
        if mode not in DIRECT_VPP_PARAMETER_MODES[key]:
            return 0
        description = descriptions[key]
        parameter = data.get(key)
        if parameter is None and allow_defaults:
            parameter = description.initvalue
        if parameter is None:
            if not allow_defaults:
                raise HomeAssistantError(
                    f"Direct VPP parameter '{description.name}' is unknown. "
                    "Configure the direct VPP targets and select the mode before updating an already active command."
                )
            raise HomeAssistantError(f"Set '{description.name}' before enabling direct VPP mode {mode}")
        if isinstance(description, BaseModbusSelectEntityDescription) and description.option_dict and isinstance(parameter, str):
            raw_option = {label: raw for raw, label in description.option_dict.items()}.get(parameter)
            if raw_option is not None:
                parameter = raw_option
        try:
            return int(parameter)
        except (TypeError, ValueError, OverflowError) as ex:
            raise HomeAssistantError(f"Invalid direct VPP parameter '{description.name}': {parameter!r}") from ex

    if mode in (8, 9):
        return 0xA0, [
            (REGISTER_U16, mode),
            (REGISTER_U16, value("power_control_mode_target_set_type_direct")),
            (REGISTER_U32, value("remotecontrol_pv_power_limit_direct")),
            (REGISTER_S32, value("remotecontrol_push_mode_power_8_9_direct")),
            (REGISTER_U16, value("remotecontrol_duration_8_direct" if mode == 8 else "remotecontrol_target_soc_9_direct")),
            (REGISTER_U16, value("remotecontrol_timeout_8_9_direct")),
        ]

    payload = [
        (REGISTER_U16, mode),
        (REGISTER_U16, value("remote_control_target_set_type_direct")),
        (REGISTER_S32, value("remotecontrol_active_power_direct")),
        (REGISTER_S32, value("remotecontrol_reactive_power_direct")),
        (REGISTER_U16, value("remotecontrol_duration_direct")),
        (REGISTER_U16, value("remotecontrol_target_soc_direct")),
        (REGISTER_U32, value("remotecontrol_target_energy_direct")),
        (REGISTER_S32, value("remotecontrol_charge_discharge_power_direct")),
        (REGISTER_U16, value("remotecontrol_timeout_direct")),
    ]
    if mode >= 4:
        payload.append((REGISTER_S32, value("remotecontrol_push_mode_power_direct")))
    return 0x7C, payload


async def async_write_direct_vpp(
    hub: Any,
    unit: int,
    description: BaseModbusNumberEntityDescription | BaseModbusSelectEntityDescription,
    parameter: int | float,
) -> None:
    """Apply parameter edits immediately, but never activate a mode implicitly."""
    is_parameter = description.key in DIRECT_VPP_PARAMETER_MODES
    # Serialize the complete read/build/write transaction with other direct VPP
    # changes and polling (including the existing autorepeat controllers).
    async with hub._poll_data_lock:
        if not hub.localsLoaded and (is_parameter or parameter != 0):
            await hub._hass.async_add_executor_job(hub.loadLocalData)

        if is_parameter:
            hub._encode_write_value(parameter, description.register_data_type or REGISTER_U16, single_register=False)
            # A select's optimistic state can outlive VPP's timeout. Ask the
            # inverter instead, using the existing Modbus Power Control readback.
            response = await hub.async_read_input_registers(unit=unit, address=0x100, count=1)
            try:
                valid_mode = response is not None and not response.isError() and len(response.registers) == 1 and response.registers[0] in range(10)
            except (AttributeError, TypeError):
                valid_mode = False
            if not valid_mode:
                raise HomeAssistantError("Cannot read the active SolaX VPP mode (input register 0x100); no VPP command was sent")
            mode = int(response.registers[0])
        else:
            mode = int(parameter)

        data = hub.data | {description.key: parameter}
        if not is_parameter or mode in DIRECT_VPP_PARAMETER_MODES[description.key]:
            address, payload = build_direct_vpp_command(mode, data, allow_defaults=not is_parameter)
            await hub.async_write_registers_multi(unit=unit, address=address, payload=payload)
            # Remember the complete successful command, including defaults from
            # explicit activation, for later edits and Home Assistant restarts.
            for key, field in _direct_vpp_descriptions().items():
                if mode in DIRECT_VPP_PARAMETER_MODES[key]:
                    hub.data[key] = data[key] if data.get(key) is not None else field.initvalue
                    entity = hub.numberEntities.get(key) or hub.selectEntities.get(key)
                    if entity is not None and entity.hass is not None and entity.enabled:
                        entity.modbus_data_updated()
            if mode != 0:
                hub.localsUpdated = True

        # Inactive-mode parameters are only prepared for the next explicit mode
        # selection. A rejected write/read must not replace the accepted values.
        hub.data[description.key] = parameter


DEFAULT_FILTER_SMOOTING_FACTOR = 5


def autorepeat_setpoint_filter(current_value: int, desired_value: int, steps: int = DEFAULT_FILTER_SMOOTING_FACTOR) -> int:
    # Simple rolling average filter for updating control setpoints to avoid oscillation
    # Time Constant = Fast Poll Interval / (ln(steps) - ln(steps-1)). Settling time is approx 5 time constants.
    return int((current_value * (steps - 1) + desired_value) / steps)


def autorepeat_function_remotecontrol_recompute(initval: int, descr: Any, datadict: dict[str, Any]) -> dict[str, Any]:
    """Remote control power calculations for SolaX inverters - Redesigned Implementation.

    This function implements the redesigned remote control calculations based on clear
    variable names and logical formulas. For detailed documentation, see:
    docs/solax-remote-control-redesigned.md

    Args:
        initval: BUTTONREPEAT_FIRST (first run), BUTTONREPEAT_LOOP (subsequent runs),
                or BUTTONREPEAT_POST (cleanup)
        descr: Entity description
        datadict: Current sensor data dictionary

    Returns:
        Dictionary with action and data for Modbus write operations
    """

    # terminate expiring loop by disabling remotecontrol
    if initval == BUTTONREPEAT_POST:
        return {"action": WRITE_MULTI_MODBUS, "data": [("remotecontrol_power_control", "Disabled")]}

    # Get control parameters
    power_control = datadict.get("remotecontrol_power_control", "Disabled")
    set_type = datadict.get("remotecontrol_set_type", "Set")
    target = datadict.get("remotecontrol_active_power", 0)
    reactive_power = datadict.get("remotecontrol_reactive_power", 0)
    rc_duration = datadict.get("remotecontrol_duration", 20)
    reap_up = datadict.get("reactive_power_upper", 0)
    reap_lo = datadict.get("reactive_power_lower", 0)
    import_limit = datadict.get("remotecontrol_import_limit", 20000)
    export_limit = datadict.get("export_control_user_limit", 20000)
    rc_timeout = datadict.get("remotecontrol_timeout", 0)

    # Get power measurements
    measured_power = datadict.get("measured_power", 0)  # Grid power (positive = import, negative = export)
    battery_capacity = datadict.get("battery_capacity", 0) or 0
    battery_min_soc = datadict.get("selfuse_discharge_min_soc", 10)

    # Parallel mode support: Use PM power if in parallel mode and we're the Master
    parallel_setting = datadict.get("parallel_setting", "Free")

    if parallel_setting == "Master":
        # Use PM (Parallel Mode) total calculated sensors
        _LOGGER.debug("[Mode1 Remote Control] Parallel mode detected (Master). Using PM sensors")
        pv_power = datadict.get("pm_total_pv_power", 0)
        inverter_power = datadict.get("pm_total_inverter_power", 0)
        battery_power_charge = datadict.get("pm_battery_power_charge", 0)
        house_load = datadict.get("pm_total_house_load", 0)  # Use the calculated PM house load or value from external sensor
    elif parallel_setting == "Slave":
        # Slaves should not execute remote control
        _LOGGER.debug("[Mode1 Remote Control] Parallel mode detected (Slave): skipping remote control")
        return {"action": WRITE_MULTI_MODBUS, "data": []}
    else:
        # Single inverter mode - use individual values
        _LOGGER.debug("[Mode1 Remote Control] Single inverter mode: Using individual sensors")
        pv_power = datadict.get("pv_power_total", 0)
        inverter_power = datadict.get("inverter_power", 0)
        battery_power_charge = datadict.get("battery_power_charge", 0)
        house_load = datadict.get("house_load", 0)

    # Grid balance is the amount of power flowing to the grid when the inverter output
    # is disabled, essentially the amount of power needed to match a grid target to the
    # inverter power required.
    generator_power = datadict.get("generator_power") or 0
    grid_balance = generator_power - house_load

    # Debug logging: Input state
    _LOGGER.debug(
        "[Mode1 Remote Control] Input state: power_control=%s, target=%sW, import_limit=%sW, export_limit=%sW, measured_power=%sW, inverter_power=%sW, pv_power=%sW, battery_power_charge=%sW, house_load=%sW, generator_power=%sW, battery_capacity=%s%%",
        power_control,
        target,
        import_limit,
        export_limit,
        measured_power,
        inverter_power,
        pv_power,
        battery_power_charge,
        house_load,
        generator_power,
        battery_capacity,
    )

    # Calculate ap_target based on control mode
    if power_control == "Enabled Power Control":
        # Direct power control - target specifies requested inverter power
        ap_target = target

    elif power_control == "Enabled Grid Control":
        # Control grid import/export while accounting for house load
        #  - Export: Require inverter output to be grid export plus house load
        #            less any already supplied by external generator or inverter.
        #    ap_target = -(-target + house_load - generator_power)
        # Import: Require inverter input to be grid import less any house,
        #         plus absorb any from external source
        #    ap_target = target - house_load + generator_power
        # Calculation for both ends up being identical.
        ap_target = target + grid_balance
        power_control = "Enabled Power Control"

    elif power_control == "Enabled Self Use":
        # Self-use emulation is equivalent to trying to maintain a grid power of
        # zero - i.e. try to neither import nor export.
        ap_target = 0 + grid_balance
        power_control = "Enabled Power Control"

    elif power_control == "Enabled Battery Control":
        # Control battery charging/discharging to target by setting inverter
        # power to be target less any already coming from PV.
        ap_target = target - pv_power
        power_control = "Enabled Power Control"

    elif power_control == "Enabled Feedin Priority":
        # Maximize grid export by using excess PV and battery
        if pv_power + grid_balance > 0:
            # If PV power alone is sufficient to push the grid balance into
            # export, then we can simply push all of the PV towards the grid.
            # If this is larger than the inverter/export limit it will be
            # internally limited and any excess PV will go to the battery.
            ap_target = 0 - pv_power
        else:
            # Otherwise even with PV we would still be importing, so push
            # enough power to balance the grid to zero import/export (self-use).
            # If the battery is drained completely, grid will cover deficit.
            ap_target = 0 + grid_balance
        power_control = "Enabled Power Control"

    elif power_control == "Enabled No Discharge":
        # Hold battery level by preventing discharge
        if battery_capacity < 98 and pv_power + grid_balance > 0:
            # If the grid balance including PV would result in an export,
            # and the battery is not fully charnged, then try to charge the
            # battery with the excess to minimise any export.
            ap_target = pv_power + grid_balance
        else:
            # When the battery is fully charged (allowing a tolerance to prevent
            # older inverters shutting down PV), or there is insufficient PV to
            # cover the grid balance, then we push only the PV power through to
            # the grid connected port. We add a little headroom so that PV output
            # can grow after e.g. clouds. This will also trickle discharge the
            # battery, keeping the SoC close to 98%.
            ap_target = 0 - pv_power - 150
        power_control = "Enabled Power Control"

    else:
        # Otherwise disabled or unknown mode. Mark as disabled.
        power_control = "Disabled"
        ap_target = target

    # Debug logging: Target calculation
    _LOGGER.debug("[Mode1 Remote Control] Target calculation: mode=%s ap_target=%sW", power_control, ap_target)

    # Phase envelope protection: Calculate safe ap_target based on phase limits
    # Get phase-specific data
    measured_power_l1: int | float | None = datadict.get("measured_power_l1", None)
    measured_power_l2: int | float | None = datadict.get("measured_power_l2", None)
    measured_power_l3: int | float | None = datadict.get("measured_power_l3", None)
    grid_voltage_l1: int | float | None = datadict.get("grid_voltage_l1", None)
    grid_voltage_l2: int | float | None = datadict.get("grid_voltage_l2", None)
    grid_voltage_l3: int | float | None = datadict.get("grid_voltage_l3", None)
    main_breaker_current_limit: int | float | None = datadict.get("main_breaker_current_limit", None)

    safe_ap_target_from_phase = None  # Initialize
    safe_ap_target_export_from_phase = None

    if (
        all(p is not None for p in [measured_power_l1, measured_power_l2, measured_power_l3])
        and all(v is not None and v > 0 for v in [grid_voltage_l1, grid_voltage_l2, grid_voltage_l3])
        and main_breaker_current_limit is not None
        and main_breaker_current_limit > 0
    ):
        # Type narrowing for mypy
        assert measured_power_l1 is not None and measured_power_l2 is not None and measured_power_l3 is not None
        assert grid_voltage_l1 is not None and grid_voltage_l2 is not None and grid_voltage_l3 is not None
        assert main_breaker_current_limit is not None

        # Calculate house load per phase using imbalance
        # Imbalance in measured_power = imbalance in house load (inverters balance)
        avg_measured_power = (measured_power_l1 + measured_power_l2 + measured_power_l3) / 3
        house_load_l1_W = (house_load / 3) + (avg_measured_power - measured_power_l1)
        house_load_l2_W = (house_load / 3) + (avg_measured_power - measured_power_l2)
        house_load_l3_W = (house_load / 3) + (avg_measured_power - measured_power_l3)

        # Convert to current
        house_current_l1 = house_load_l1_W / grid_voltage_l1
        house_current_l2 = house_load_l2_W / grid_voltage_l2
        house_current_l3 = house_load_l3_W / grid_voltage_l3

        # Calculate measured phase currents for comparison
        measured_current_l1 = abs(measured_power_l1) / grid_voltage_l1
        measured_current_l2 = abs(measured_power_l2) / grid_voltage_l2
        measured_current_l3 = abs(measured_power_l3) / grid_voltage_l3

        # Find worst phase
        house_currents = [house_current_l1, house_current_l2, house_current_l3]
        worst_phase_house_current = max(house_currents)
        worst_phase_idx = house_currents.index(worst_phase_house_current)
        [grid_voltage_l1, grid_voltage_l2, grid_voltage_l3][worst_phase_idx]

        _LOGGER.debug(
            "[Mode1 Remote Control] Phase currents - Measured: L1=%.2fA L2=%.2fA L3=%.2fA | House: L1=%.2fA L2=%.2fA L3=%.2fA | worst=L%d",
            measured_current_l1,
            measured_current_l2,
            measured_current_l3,
            house_current_l1,
            house_current_l2,
            house_current_l3,
            worst_phase_idx + 1,
        )

        # Calculate safe ap_target for IMPORTS to keep worst phase below 59.85A
        # worst_phase: house_current + (ap_target_current / 3) ≤ 59.85A
        # Solve: ap_target ≤ (59.85A - house_current) × 3 × avg_voltage
        max_phase_current_limit = main_breaker_current_limit * 0.95  # 59.85A
        remaining_current_A = max_phase_current_limit - worst_phase_house_current

        if remaining_current_A > 0:
            avg_voltage = (grid_voltage_l1 + grid_voltage_l2 + grid_voltage_l3) / 3
            safe_ap_target_from_phase = remaining_current_A * 3 * avg_voltage

            _LOGGER.debug(
                "[Mode1 Remote Control] Phase protection (import): L%d house=%.2fA limit=%.2fA remaining=%.2fA safe_ap_target=%.1fW",
                worst_phase_idx + 1,
                worst_phase_house_current,
                max_phase_current_limit,
                remaining_current_A,
                safe_ap_target_from_phase,
            )
        else:
            safe_ap_target_from_phase = 0
            _LOGGER.warning(
                "[Mode1 Remote Control] Phase protection (import): L%d house=%.2fA at or above limit %.2fA - blocking imports",
                worst_phase_idx + 1,
                worst_phase_house_current,
                max_phase_current_limit,
            )

        # Calculate safe ap_target for EXPORTS to keep best phase below 59.85A
        # For exports, phase with LOWEST house load exports MOST
        # best_phase (min house): (export_current / 3) - house_current ≤ 59.85A
        # Solve: export_current ≤ (59.85A + house_current) × 3
        # ap_target = -export_current, so: ap_target ≥ -(59.85A + min_house_current) × 3 × avg_voltage
        min_phase_house_current = min(house_currents)
        best_phase_idx = house_currents.index(min_phase_house_current)

        # Maximum export current that keeps best phase below limit
        max_export_current_per_phase = max_phase_current_limit + min_phase_house_current
        safe_export_total_current = max_export_current_per_phase * 3
        safe_ap_target_export_from_phase = -(safe_export_total_current * avg_voltage)

        _LOGGER.debug(
            "[Mode1 Remote Control] Phase protection (export): L%d house=%.2fA (lowest) limit=%.2fA safe_ap_target=%.1fW (negative)",
            best_phase_idx + 1,
            min_phase_house_current,
            max_phase_current_limit,
            safe_ap_target_export_from_phase,
        )

    # Apply bounds checking based on ap_target sign
    old_ap_target = ap_target
    if ap_target > 0:
        # Importing (positive = import)
        # Inverter input cannot be more than the import limit on top of the
        # existing generator/home grid balance.
        import_bound = import_limit + grid_balance

        # Apply phase protection limit if available
        if safe_ap_target_from_phase is not None:
            import_bound = min(import_bound, safe_ap_target_from_phase)

        ap_target = min(ap_target, import_bound)
        _LOGGER.debug(
            "[Mode1 Remote Control] Import bounds: ap_target=%sW import_bound=%sW import_limit=%sW house_load=%sW generator_power=%sW total_import=%sW",
            ap_target,
            import_bound,
            import_limit,
            house_load,
            generator_power,
            ap_target - grid_balance,
        )
    elif ap_target < 0:
        # Exporting (negative = export).
        # Inverter output cannot be more than the export limit on top of
        # the existing generator/home grid balance
        export_bound = grid_balance - export_limit

        # Apply phase protection limit if available
        if safe_ap_target_export_from_phase is not None:
            export_bound = max(export_bound, safe_ap_target_export_from_phase)

        ap_target = max(ap_target, export_bound)
        _LOGGER.debug(
            "[Mode1 Remote Control] Export bounds: ap_target=%sW export_bound=%sW export_limit=%sW house_load=%sW generator_power=%sW",
            ap_target,
            export_bound,
            export_limit,
            house_load,
            generator_power,
        )
    # If ap_target = 0, no bounds checking needed

    # Debug logging: Bounds checking
    if old_ap_target != ap_target:
        _LOGGER.debug(
            "[Mode1 Remote Control] Bounds checking: initial_ap_target=%sW final_ap_target=%sW adjusted_by=%sW",
            old_ap_target,
            ap_target,
            old_ap_target - ap_target,
        )

    # Battery minimum SoC protection
    old_ap_target = ap_target
    if battery_capacity <= battery_min_soc:
        # Battery is at or below minimum SoC, so limit target to
        # allow pushes of no more than current PV power to prevent
        # further discharge of the battery (or at the very least
        # try to reduce it to no more than a trickle).
        ap_target = max(ap_target, 0 - pv_power)
    if old_ap_target != ap_target:
        _LOGGER.debug(
            "[Mode1 Remote Control] Battery SoC checking: initial_ap_target=%sW final_ap_target=%sW adjusted_by=%sW",
            old_ap_target,
            ap_target,
            old_ap_target - ap_target,
        )

    # Prepare result data
    res = [
        ("remotecontrol_power_control", power_control),
        ("remotecontrol_set_type", set_type),
        ("remotecontrol_active_power", ap_target),
        ("remotecontrol_reactive_power", max(min(reap_up, reactive_power), reap_lo)),
        ("remotecontrol_duration", rc_duration),
        (REGISTER_U16, 0),  # dummy target soc
        (REGISTER_U32, 0),  # dummy target energy Wh
        (REGISTER_S32, 0),  # dummy target charge/discharge power
        ("remotecontrol_timeout", rc_timeout),
    ]

    if power_control == "Disabled":
        autorepeat_stop(datadict, "remotecontrol_trigger")

    _LOGGER.debug("Evaluated remotecontrol_trigger: corrected/clamped values: %s", res)
    return {"action": WRITE_MULTI_MODBUS, "data": res}


def autorepeat_bms_charge(datadict: dict[str, Any], battery_capacity: float, max_charge_soc: float, available: float) -> tuple[int, int, int, int]:
    # Determines max rate for charging battery

    # User cap (% of BMS max charge power).
    factor_pct = datadict.get("export_first_battery_charge_limit_8_9", 100)
    try:
        f = max(0.0, min(1.0, float(factor_pct) / 100.0))
    except Exception:
        f = 1.0

    # Near full charge rate limit
    chargeable_soc = max(0, max_charge_soc - battery_capacity)
    if chargeable_soc <= 4:
        # For last few % of charge, further reduce the rate limit to account
        # for non-ideal charging curves and reduce battery wear
        f = f * (float(chargeable_soc + 2.0) / 6.0)

    # Determine battery max charge power
    if datadict.get("parallel_setting", "Free") != "Free":
        # For parallel, use the PM charge power limit
        bms_cap_w = datadict.get("pm_charge_power_limit", 0)
    else:
        # Otherwise try first reading limit from total sensor
        bms_cap_w = datadict.get("battery_max_charge_power", None)
        if not isinstance(bms_cap_w, (int, float)) or bms_cap_w <= 0:
            # If not available, try summing individual BMS estimates
            bms_1_cap_w = datadict.get("bms_max_charge", None) or 0
            bms_2_cap_w = datadict.get("bms_2_max_charge", None) or 0
            bms_cap_w = bms_1_cap_w + bms_2_cap_w
        if bms_cap_w <= 0:
            # If still not found, failback guess using default voltage and max charge current
            bms_cap_w = datadict.get("battery_charge_max_current", 20) * 360
        bms_cap_w = int(bms_cap_w)

    # Cap BMS charge to user defined percentage. f is in range 0-1 so this is always same or lower
    pct_cap_w = int(f * bms_cap_w)

    # If battery can be charged
    if battery_capacity < max_charge_soc:
        # Limit to charge rate to lesser of the available
        # power and the %age capped charge limit.
        max_charge = int(max(0, pct_cap_w))
        desired_charge = int(max(0, min(available, pct_cap_w)))
    else:
        # Can't charge the battery
        max_charge = 0
        desired_charge = 0

    return desired_charge, max_charge, bms_cap_w, pct_cap_w


def autorepeat_function_powercontrolmode8_recompute(initval: int, descr: Any, datadict: dict[str, Any]) -> dict[str, Any]:
    # initval = BUTTONREPEAT_FIRST means first run;
    # initval = BUTTONREPEAT_LOOP means subsequent runs for button autorepeat value functions
    # initval = BUTTONREPEAT_POST means final call for cleanup, normally no action needed
    if initval == BUTTONREPEAT_POST:
        datadict["remotecontrol_current_pushmode_power"] = None
        datadict["remotecontrol_current_pv_power_limit"] = None
        return {
            "action": WRITE_MULTI_MODBUS,
            "data": [
                (
                    "remotecontrol_power_control_mode",
                    "Disabled",
                )
            ],
        }
    # See mode 8 and 9 of doc https://kb.solaxpower.com/solution/detail/2c9fa4148ecd09eb018edf67a87b01d2
    power_control = datadict.get("remotecontrol_power_control_mode", "Disabled")
    curmode = datadict.get("modbus_power_control", "unknown")
    set_type = datadict.get("remotecontrol_set_type", "Set")  # Set for simplicity; otherwise First time should be Set, subsequent times Update
    setpvlimit = datadict.get("remotecontrol_pv_power_limit", 10000)
    pushmode_power = datadict.get("remotecontrol_push_mode_power_8_9", 0)
    target_soc = datadict.get("remotecontrol_target_soc_8_9", 95)
    min_discharge_soc = max(datadict.get("remotecontrol_minimum_soc_8_9", 10), datadict.get("selfuse_discharge_min_soc", 10))
    # rc_duration = datadict.get("remotecontrol_duration", 20)
    import_limit = datadict.get("remotecontrol_import_limit", 20000)
    measured_power = datadict.get("measured_power") or 0
    battery_capacity = datadict.get("battery_capacity") or 0
    rc_timeout = datadict.get("remotecontrol_timeout", 2)
    timeout_motion = datadict.get("remotecontrol_timeout_next_motion", "VPP Off")
    filter_steps = datadict.get("remotecontrol_smoothing_factor") or DEFAULT_FILTER_SMOOTING_FACTOR

    # Parallel mode support: Use PM power if in parallel mode and we're the Master
    parallel_setting = datadict.get("parallel_setting", "Free")

    if parallel_setting == "Master":
        # Use PM (Parallel Mode) total calculated sensors
        _LOGGER.debug("[Mode8 Remote Control] Parallel mode detected (Master). Using PM sensors")
        pv = datadict.get("pm_total_pv_power", 0)
        inverter_power = datadict.get("pm_total_inverter_power", 0)
        battery_charge = datadict.get("pm_battery_power_charge", 0)
        houseload = datadict.get("pm_total_house_load", 0)  # Use the calculated PM house load or value from external sensor
        houseload_alt = houseload
        inverter_limit = datadict.get("remotecontrol_pm_inverter_limit", 60000)  # Limit set in localDataCallback.
    elif parallel_setting == "Slave":
        # Slaves should not execute remote control
        _LOGGER.debug("[Mode8 Remote Control] Parallel mode detected (Slave): skipping remote control")
        return {"action": WRITE_MULTI_MODBUS, "data": []}
    else:
        # Single inverter mode - use individual values
        _LOGGER.debug("[Mode8 Remote Control] Single inverter mode: Using individual sensors")
        pv = datadict.get("pv_power_total", 0)
        inverter_power = datadict.get("inverter_power", 0)
        battery_charge = int(datadict.get("battery_power_charge", 0) or 0)
        houseload = datadict.get("house_load", 0)
        houseload_alt = datadict.get("house_load_alt", 0)
        inverter_limit = datadict.get("inverter_power_type", 30000)

    # Grid balance is the amount of power flowing to the grid when the inverter output
    # is disabled, essentially the amount of power needed to match a grid target to the
    # inverter power required.
    # Use the alternative house load for house load measurement, clamping house load to
    # strictly positive values (negative house load makes no sense and is likely glitch
    # in calculation function).
    generator_power = datadict.get("generator_power") or 0
    grid_balance = generator_power - max(houseload_alt, 0)

    # Debug logging: Input state
    _LOGGER.debug(
        "[Mode8 Remote Control] Input state: power_control=%s, import_limit=%sW, measured_power=%sW, inverter_power=%sW, pv=%sW, battery_charge=%sW, houseload_alt=%sW, generator_power=%sW, battery_capacity=%s%%",
        power_control,
        import_limit,
        measured_power,
        inverter_power,
        pv,
        battery_charge,
        houseload_alt,
        generator_power,
        battery_capacity,
    )

    if power_control == "Mode 8 - PV and BAT control - Duration":
        pvlimit = setpvlimit  # import capping is done later
    elif power_control == "Negative Injection Price":
        # --- Negative Injection Price (Mode 8 custom) ---
        # Controller goals:
        # 1) If PV < house load (deficit): discharge the battery up to the deficit (respecting min SOC),
        #    aiming to prefer a slight grid import bias over export bias.
        # 2) If PV ≥ house load (surplus): let PV feed the battery first. PV limit is then adjusted using
        #    bounded step changes based on the measured power to prevent export.
        # 3) Use Target SoC as an upper limit for charging the battery. Once that is reached, limit PV
        #    output to prevent further charging and export.

        # SOC bounds
        max_charge_soc = min(target_soc, datadict.get("battery_charge_upper_soc", 100))
        charge_soc_hysteresis = datadict.get("negative_injection_battery_hysteresis", 2)
        # bias towards import
        export_target = int(datadict.get("negative_injection_bias_w", -50) or -50)
        export_deadband_w = int(datadict.get("export_feedback_deadband_w", 50) or 50)
        pv_unlimited_step = int(datadict.get("pv_unlimited_delta_w", 1000) or 1000)

        # Local copies
        pvlimit = setpvlimit
        pv_threshold = pv + pv_unlimited_step  # point at which PV is considered to be not actively limited
        cur_pvlimit = max(0, setpvlimit if (cur_pvlimit := datadict.get("remotecontrol_current_pv_power_limit", None)) is None else cur_pvlimit)
        cur_push = (-battery_charge) if (cur_push := datadict.get("remotecontrol_current_pushmode_power", None)) is None else cur_push
        pushmode_power = 0  # +ve = discharge, -ve = charge

        # Debug inputs
        _LOGGER.debug(
            "[Mode8 Negative Injection] inputs pv=%sW hl=%sW hl_alt=%sW (using hl_alt) generator=%sW measured_power=%sW imp_lim=%sW soc=%s%% min_soc=%s%% max_soc=%s%% cur_pvlimit=%sW last_push=%sW battery_charge=%sW",
            pv,
            houseload,
            houseload_alt,
            generator_power,
            measured_power,
            import_limit,
            battery_capacity,
            min_discharge_soc,
            max_charge_soc,
            cur_pvlimit,
            cur_push,
            battery_charge,
        )

        if pv + grid_balance >= 0 or cur_pvlimit < min(setpvlimit, pv_threshold):
            # Surplus or limited pv path: battery is requested to charge at up to the rate
            # limit from PV alone then use measured export as the control signal to adjust PV limit.
            # Below target: PV should be reduced to prevent export.
            # At/above target: PV can be increased to reduce import in bounded steps.
            # If PV is being actively limited, continue in this loop to release PV restriction slowly.
            current_charge = -cur_push
            surplus = current_charge + measured_power - export_target
            control_state = "surplus" if pv + grid_balance >= 0 else "clipping"

            # Battery gets surplus up to BMS limit
            desired_charge, max_charge, bms_cap_w, pct_cap_w = autorepeat_bms_charge(datadict, battery_capacity, max_charge_soc, surplus)

            # Setpoint filter to slow down changes to battery
            selected_charge = autorepeat_setpoint_filter(current_charge, desired_charge, filter_steps)
            pushmode_power = -selected_charge

            # Any surplus not able to feed into the battery needs to be corrected through PV limiting
            error = surplus - selected_charge

            if abs(error) <= export_deadband_w:
                target_pvlimit = cur_pvlimit
                if desired_charge < max_charge and battery_capacity < max_charge_soc - charge_soc_hysteresis:
                    # If the battery can be charged more than it currently is being, then once stable
                    # allow the limit to be increased to see if we can absorb more output from the PV,
                    # but only if the battery has plenty of headroom to absorb an increase.
                    control_reason = "hold-increase-pv"
                    target_pvlimit = min(setpvlimit, cur_pvlimit + (max_charge - desired_charge))
                else:
                    # Otherwise hold
                    control_reason = "hold"
                    target_pvlimit = cur_pvlimit
            elif error > 0:
                if cur_pvlimit > pv_threshold:
                    # If the current PV limit is above any active PV limiting, then we will make
                    # a much larger step to allow for a faster response. Otherwise the steps will
                    # not actually achieve anything for several loops.
                    cur_pvlimit = pv_threshold
                    control_reason = "error-decrease-pv-fast"
                else:
                    control_reason = "error-decrease-pv"
                target_pvlimit = max(0, cur_pvlimit - error)
            else:
                target_pvlimit = min(setpvlimit, cur_pvlimit - error)
                control_reason = "error-increase-pv"

            # Filter the setpoint to avoid oscillation
            pvlimit = autorepeat_setpoint_filter(cur_pvlimit, target_pvlimit, filter_steps)

            _LOGGER.debug(
                "[Mode8 Negative Injection] %s: surplus=%sW export_target=%sW error=%sW pvtarget=%sW reason=%s bms_cap≈%sW pct_cap=%sW desired_charge=%sW -> charge=%sW pvlimit=%sW",
                control_state,
                surplus,
                export_target,
                error,
                target_pvlimit,
                control_reason,
                bms_cap_w,
                pct_cap_w,
                desired_charge,
                selected_charge,
                pvlimit,
            )

        else:
            # Deficit path: discharge battery up to the current house deficit (if SOC allows).
            # Note this is only reached if pvlimit has been restored to above the house load by
            # the limited pv path and we therefore have insufficient PV to cover the load.
            deficit = export_target - pv - grid_balance
            if battery_capacity > min_discharge_soc:
                desired_push = min(deficit, 30000)
                pushmode_power = autorepeat_setpoint_filter(cur_push, desired_push, filter_steps)
            else:
                desired_push = 0
                pushmode_power = 0
            _LOGGER.debug(
                "[Mode8 Negative Injection] deficit: deficit=%sW export_target=%sW soc=%s%% desired_push=%sW -> chosen_push=%sW",
                deficit,
                export_target,
                battery_capacity,
                desired_push,
                pushmode_power,
            )
    elif power_control == "Negative Injection and Consumption Price":
        # Disables PV and charges as fast as possible from the grid
        pvlimit = 0
        # Set maximum charge limit, respecting optional target SoC
        max_charge_soc = min(target_soc, datadict.get("battery_charge_upper_soc", 100))
        # Determine currently requested charge rate to allow filtering
        cur_push = (-battery_charge) if (cur_push := datadict.get("remotecontrol_current_pushmode_power", None)) is None else cur_push
        current_charge = -cur_push
        # Debug inputs
        _LOGGER.debug(
            "[Mode8 Negative Injection and Consumption Price] inputs hl=%sW hl_alt=%sW (using hl_alt) generator=%sW imp_lim=%sW soc=%s%% max_soc=%s%% last_push=%sW battery_charge=%sW",
            houseload,
            houseload_alt,
            generator_power,
            import_limit,
            battery_capacity,
            max_charge_soc,
            current_charge,
            battery_charge,
        )
        # Use house load to determine maximum available power from the grid
        available = max(import_limit + grid_balance, 0)
        # Request maximum allowed charge rate based on current SoC
        desired_charge, max_charge, bms_cap_w, pct_cap_w = autorepeat_bms_charge(datadict, battery_capacity, max_charge_soc, available)
        # Setpoint filter to slow down changes to battery
        selected_charge = autorepeat_setpoint_filter(current_charge, desired_charge, filter_steps)
        pushmode_power = -selected_charge

        _LOGGER.debug(
            "[Mode8 Negative Injection and Consumption Price] charge: available=%sW within_bms=%sW bms_cap≈%sW pct_cap=%sW desired=%sW -> charge=%sW",
            available,
            max_charge,
            bms_cap_w,
            pct_cap_w,
            desired_charge,
            selected_charge,
        )
    elif power_control == "Enabled Feedin Priority":
        # Attempts to push all PV to the home/grid.
        # If PV is insufficient to cover house load, battery will discharge to make up the difference.
        # If PV is greater than the combined house load and export limit, PV will be curtailed and the
        # battery will still not be charged. Try "Export-First Battery Limit" to allow battery to charge
        # with excess beyond export limit.
        pvlimit = setpvlimit
        # Determine currently requested charge rate to allow filtering
        cur_push = (-battery_charge) if (cur_push := datadict.get("remotecontrol_current_pushmode_power", None)) is None else cur_push
        # Debug inputs
        _LOGGER.debug(
            "[Mode8 Feedin Priority] inputs pv=%sW hl=%sW hl_alt=%sW (using hl_alt) generator=%sW soc=%s%% min_soc=%s%% last_push=%sW battery_charge=%sW",
            pv,
            houseload,
            houseload_alt,
            generator_power,
            battery_capacity,
            min_discharge_soc,
            cur_push,
            battery_charge,
        )

        # Check for surplus
        if pv + grid_balance >= 0:
            # If so, prevent charge. Everything goes to the grid.
            pushmode_power = 0
        else:
            # In deficit, request only enough from the battery to make up for insufficient PV
            export_deadband_w = int(datadict.get("export_feedback_deadband_w", 50) or 50)
            deficit = export_deadband_w - pv - grid_balance
            if battery_capacity > min_discharge_soc:
                desired_push = min(deficit, 30000)
                pushmode_power = autorepeat_setpoint_filter(cur_push, desired_push, filter_steps)
                # Safety: do not discharge above the instantaneous deficit.
                if pushmode_power > deficit:
                    _LOGGER.debug(
                        "[Mode8 Feedin Priority] clamp discharge to deficit: push=%sW -> %sW (pv=%sW hl/gen=%sW)",
                        pushmode_power,
                        deficit,
                        pv,
                        -grid_balance,
                    )
                    pushmode_power = deficit
            else:
                desired_push = 0
                pushmode_power = 0

            _LOGGER.debug(
                "[Mode8 Feedin Priority] deficit: deficit=%sW soc=%s%% desired_push=%sW -> chosen_push=%sW",
                deficit,
                battery_capacity,
                desired_push,
                pushmode_power,
            )
        # Final debug and state
        net_flow = pv + grid_balance + pushmode_power
        _LOGGER.debug("[Mode8 Feedin Priority] result: push=%sW pvlimit=%sW net_flow=%sW (>0 export, <0 import)", pushmode_power, pvlimit, net_flow)
    elif power_control == "Enabled No Discharge":
        # --- Battery No-Discharge (Mode 8 custom)
        # Split PV surplus into (a) battery charging up to charge rate limit (b) grid export if any excess
        # In deficit (house load > PV), prevent battery discharge, making up difference by importing from grid

        # SOC bounds
        max_charge_soc = datadict.get("battery_charge_upper_soc", 100)

        # Local copies
        pushmode_bias = pushmode_power  # Use requested push power as a bias for the battery charge rate (e.g. to allow trickle charge)
        pvlimit = setpvlimit
        pushmode_power = 0  # +ve = discharge, -ve = charge

        # Determine currently requested charge rate to allow filtering
        cur_push = (-battery_charge) if (cur_push := datadict.get("remotecontrol_current_pushmode_power", None)) is None else cur_push
        # Debug inputs
        _LOGGER.debug(
            "[Mode8 No-Discharge] inputs pv=%sW hl=%sW hl_alt=%sW (using hl_alt) generator=%sW soc=%s%% max_soc=%s%% last_push=%sW battery_charge=%sW",
            pv,
            houseload,
            houseload_alt,
            generator_power,
            battery_capacity,
            max_charge_soc,
            cur_push,
            battery_charge,
        )

        # Current error between grid target, the actual measured grid power, and any power we are
        # currently requesting from the battery.
        # We set a grid target of 0 to try and encourage PV to go to the battery by default. If we
        # get a negative balance, we can charge the battery up to that amount. Otherwise we must
        # clamp discharge to 0 to hold the battery SoC.
        # If the measured grid power is positive it means we can try to chanrge the battery more
        # if within BMS limit. Alternatively if grid power is negative and we are currently charging
        # the battery we can try to reduce the charge rate to reduce import.
        # If after reducing requested charge to zero we are still importing, keep the battery
        # clamped to zero to prevent any discharge.
        # Any surplus beyond charging the battery at max rate will end up going to the grid up to
        # the user export limit, beyond which the inverter will curtail PV automatically. A user
        # set PV limit can also still be applied.
        grid_target = 0
        power_balance = grid_target - measured_power + cur_push
        if power_balance < 0:
            # Either surplus export we can use to charge the battery, or we are currently
            # charging the battery too much and need to reduce it.
            surplus = -power_balance
            # Request all surplus charge the battery if possible based on current SoC
            desired_charge, max_charge, bms_cap_w, pct_cap_w = autorepeat_bms_charge(datadict, battery_capacity, max_charge_soc, surplus)
            # Setpoint filter to slow down changes to battery
            selected_charge = autorepeat_setpoint_filter(-cur_push, desired_charge, filter_steps)
            pushmode_power = min(-selected_charge, 0)
            # If there is any left over, it will go to the grid.

            _LOGGER.debug(
                "[Mode8 No-Discharge] charge-first: surplus=%sW within_bms=%sW surplus_export=%sW pvlimit=%sW bms_cap≈%sW pct_cap=%sW -> charge=%sW",
                surplus,
                max_charge,
                max(0, surplus - selected_charge),
                pvlimit,
                bms_cap_w,
                pct_cap_w,
                desired_charge,
            )

        else:
            # Deficit. Hold battery SoC, using grid import instead.
            deficit = power_balance
            pushmode_power = 0

            _LOGGER.debug("[Mode8 No-Discharge] deficit: deficit=%sW hold-soc=%s%% -> push=0W", deficit, battery_capacity)

        # Apply the user bias. This is a fixed constant so is applied after the target is calculated.
        pushmode_power = pushmode_power + pushmode_bias

        # Final debug and state
        net_flow = min(pvlimit, pv) + grid_balance + pushmode_power
        _LOGGER.debug(
            "[Mode8 No-Discharge] estimated result: push=%sW pvlimit=%sW net_flow=%sW (>0 export, <0 import)", pushmode_power, pvlimit, net_flow
        )

    elif power_control == "Export-First Battery Limit":
        # --- Export-First Battery Limit (Mode 8 custom) ---
        # Controller goals (no PV limit adjustments in this mode):
        # 1) If PV < house load (deficit): discharge the battery up to the deficit (respecting min SOC).
        # 2) If PV ≥ house load (surplus): let PV feed the grid first and only charge the battery once
        #    measured export is at or above the configured cap.
        # 3) Ensure that we don't exceed the inverter power limit in the calculations so that PV above
        #    this limit is allocated to the battery charge rather than being limited.

        # SOC bounds
        max_charge_soc = min(target_soc, datadict.get("battery_charge_upper_soc", 100))
        # Keep a small gap below the inverter's own export cap so our loop does not
        # constantly fight the inverter's internal export limiter.
        export_margin_w = int(datadict.get("export_first_export_margin_w", 150) or 0)
        export_limit = datadict.get("export_control_user_limit", 30000)
        export_deadband_w = int(datadict.get("export_feedback_deadband_w", 50) or 50)

        # Local copies
        pvlimit = setpvlimit
        cur_pvlimit = max(0, setpvlimit if (cur_pvlimit := datadict.get("remotecontrol_current_pv_power_limit", None)) is None else cur_pvlimit)
        cur_push = (-battery_charge) if (cur_push := datadict.get("remotecontrol_current_pushmode_power", None)) is None else cur_push
        pushmode_power = 0  # +ve = discharge, -ve = charge

        # Debug inputs
        _LOGGER.debug(
            "[Mode8 Export-First] inputs pv=%sW hl=%sW hl_alt=%sW (using hl_alt) generator=%sW, measured_power=%sW exp_lim=%sW export_margin=%sW inverter_limit=%sW soc=%s%% min_soc=%s%% max_soc=%s%% cur_pvlimit=%sW last_push=%sW battery_charge=%sW",
            pv,
            houseload,
            houseload_alt,
            generator_power,
            measured_power,
            export_limit,
            export_margin_w,
            inverter_limit,
            battery_capacity,
            min_discharge_soc,
            max_charge_soc,
            cur_pvlimit,
            cur_push,
            battery_charge,
        )

        if pv + grid_balance >= 0:
            # Surplus path: use measured export as the control signal.
            # Below target: battery should not charge and may need to back off existing charge.
            # At/above target: battery can absorb the excess in bounded steps.

            # Surplus is anything beyond what can cover our export target and house load.
            # Clamp this output target to the inverters output limit. Apply a margin to
            # account for measurement inaccuracies.
            desired_output = export_limit - grid_balance
            control_state = "surplus" if desired_output <= inverter_limit else "limited"
            surplus = max(0, pv - (min(inverter_limit, desired_output) - export_margin_w))

            # Battery gets surplus up to BMS limit
            desired_charge, max_charge, bms_cap_w, pct_cap_w = autorepeat_bms_charge(datadict, battery_capacity, max_charge_soc, surplus)
            current_charge = -cur_push

            # Setpoint filter to slow down changes to battery to limit oscillation
            selected_charge = autorepeat_setpoint_filter(current_charge, desired_charge, filter_steps)

            # If current selected charge is higher than surplus PV (due to filter lag)
            # clamp to PV to avoid grid import. This essentially means the filtering is
            # fast at reacting to PV dips, but slows increasing charge which should still
            # limit oscillation.
            if selected_charge > surplus:
                selected_charge = surplus

            # Any surplus not able to feed into the battery should be handled by inverter
            # self-limiting PV output.
            error = surplus - selected_charge

            # Push mode is negative
            pushmode_power = -selected_charge

            _LOGGER.debug(
                "[Mode8 Export-First] %s: surplus=%sW inverter_limit=%sW error=%sW bms_cap≈%sW pct_cap=%sW desired_charge=%sW -> charge=%sW pvlimit=%sW balance=%sW",
                control_state,
                surplus,
                inverter_limit,
                error,
                bms_cap_w,
                pct_cap_w,
                desired_charge,
                selected_charge,
                pvlimit,
                grid_balance,
            )

        else:
            # Deficit path: discharge battery up to the current house deficit (if SOC allows).
            deficit = export_deadband_w - grid_balance - pv
            if battery_capacity > min_discharge_soc:
                desired_push = min(deficit, 30000)
                pushmode_power = autorepeat_setpoint_filter(cur_push, desired_push, filter_steps)
                # Safety: do not discharge above the instantaneous deficit.
                if pushmode_power > deficit:
                    _LOGGER.debug(
                        "[Mode8 Export-First] clamp discharge to deficit: push=%sW -> %sW (pv=%sW balance=%sW)",
                        pushmode_power,
                        deficit,
                        pv,
                        grid_balance,
                    )
                    pushmode_power = deficit
            else:
                desired_push = 0
                pushmode_power = 0

            _LOGGER.debug(
                "[Mode8 Export-First] deficit: deficit=%sW soc=%s%% desired_push=%sW -> chosen_push=%sW",
                deficit,
                battery_capacity,
                desired_push,
                pushmode_power,
            )

        # Final debug and state
        net_flow = pv + grid_balance + pushmode_power
        _LOGGER.debug("[Mode8 Export-First] result: push=%sW pvlimit=%sW net_flow=%sW (>0 export, <0 import)", pushmode_power, pvlimit, net_flow)
    elif power_control == "Enabled Grid Control":
        # --- Enabled Grid Control (Mode 8 custom) ---
        # Controller goals:
        # The aim is to achieve a constant power at the grid connection. PV will not be curtailed.
        # 1) If measured export ≥ required export (export surplus), charge battery with excess PV if
        #    possible. Export will be higher than target if excess PV.
        # 2) If measured export < required export (export deficit), discharge battery to make up deficit
        #    if possible, otherwise let export reduce. Swap to import if house load exceeds local sources.
        # 3) If measured import ≥ required import (import deficit), use PV or battery to make up deficit where
        #    possible. Import will be higher than target if insufficient local sources.
        # 4) If measured import < required import (import surplus), charge battery with surplus from grid. If
        #    there is PV, that will also charge battery. If battery cannot be charged import will drop
        #    and may switch to export if excess PV.

        # Don't limit PV beyond user requirement.
        pvlimit = setpvlimit

        # Pushmode power specifies power at grid connected port, where +ve indicates
        # export and -ve indicates import.
        grid_target = pushmode_power  # +ve = export, -ve = import
        pushmode_power = 0  # +ve = discharge, -ve = charge

        # SOC bounds
        max_charge_soc = min(target_soc, datadict.get("battery_charge_upper_soc", 100))

        # Determine currently requested charge rate to allow filtering
        cur_push = (-battery_charge) if (cur_push := datadict.get("remotecontrol_current_pushmode_power", None)) is None else cur_push
        # Debug inputs
        _LOGGER.debug(
            "[Mode8 Grid Control] inputs grid_target=%sW pv=%sW hl=%sW hl_alt=%sW (using hl_alt) soc=%s%% min_soc=%s%% max_soc=%s%% last_push=%sW battery_charge=%sW",
            grid_target,
            pv,
            houseload,
            houseload_alt,
            battery_capacity,
            min_discharge_soc,
            max_charge_soc,
            cur_push,
            battery_charge,
        )

        # Current error between grid target, the actual measured grid power, and any power we are
        # currently requesting from the battery. Negative means we are are not charging the battery
        # enough, positive meas we need to discharge it more to achieve balance.
        power_balance = grid_target - measured_power + cur_push
        if power_balance <= 0:
            # Surplus, charge the battery where possible
            surplus = -power_balance
            # Request all surplus charge the battery if possible based on current SoC
            desired_charge, max_charge, bms_cap_w, pct_cap_w = autorepeat_bms_charge(datadict, battery_capacity, max_charge_soc, surplus)
            # Setpoint filter to slow down changes to battery
            selected_charge = autorepeat_setpoint_filter(-cur_push, desired_charge, filter_steps)
            pushmode_power = -selected_charge

            _LOGGER.debug(
                "[Mode8 Grid Control] charge: surplus=%sW within_bms=%sW bms_cap≈%sW pct_cap=%sW -> desired=%sW actual=%sW",
                surplus,
                max_charge,
                bms_cap_w,
                pct_cap_w,
                desired_charge,
                selected_charge,
            )
        else:
            # Deficit, discharge the battery where possible
            deficit = power_balance
            if battery_capacity > min_discharge_soc:
                desired_push = min(deficit, 30000)
                pushmode_power = autorepeat_setpoint_filter(cur_push, desired_push, filter_steps)
            else:
                desired_push = 0
                pushmode_power = 0

            _LOGGER.debug(
                "[Mode8 Grid Control] discharge: deficit=%sW soc=%s%% desired_push=%sW -> chosen_push=%sW",
                deficit,
                battery_capacity,
                desired_push,
                pushmode_power,
            )
        # Final debug and state
        net_flow = pv + grid_balance + pushmode_power
        _LOGGER.debug("[Mode8 Grid Control] result: push=%sW pvlimit=%sW net_flow=%sW (>0 export, <0 import)", pushmode_power, pvlimit, net_flow)
    else:
        # Otherwise disabled or unknown mode. Mark as disabled.
        power_control = "Disabled"
        pvlimit = setpvlimit
    # limit import to max import (capacity tarif in some countries)
    excess_import = houseload - pv - pushmode_power - import_limit
    if excess_import > 0:
        old_pushmode_power = pushmode_power
        pushmode_power = pushmode_power + excess_import  # reduce import
        _LOGGER.debug("import shaving: old_pushmode_power:%sW new pushmode_power:%sW", old_pushmode_power, pushmode_power)

    # If commanding a discharge, but the battery capacity is at minimum
    if pushmode_power > 0 and battery_capacity <= min_discharge_soc:
        # Then stop pushing.
        _LOGGER.debug("minimum soc limiter: requested pushmode_power:%sW but clamping to 0W", pushmode_power)
        pushmode_power = 0

    # res sequence only valid for mode 8 and  submodes of mode 8
    res = [
        (
            "remotecontrol_power_control_mode",
            "Mode 8 - PV and BAT control - Duration",
        ),
        (
            "remotecontrol_set_type",
            set_type,
        ),
        (
            "remotecontrol_pv_power_limit",
            pvlimit,
        ),
        (
            "remotecontrol_push_mode_power_8_9",
            pushmode_power,
        ),
        # (
        #    "remotecontrol_duration",
        #    rc_duration,
        # ),
        (
            "remotecontrol_timeout",
            rc_timeout,
        ),
        (
            "remotecontrol_timeout_next_motion",
            timeout_motion,
        ),
    ]
    if initval != BUTTONREPEAT_FIRST and curmode != "Individual Setting - Duration Mode":
        _LOGGER.warning("autorepeat mode 8 changed curmode: %s; battery: %s; mode: %s", curmode, battery_capacity, power_control)
    if power_control == "Disabled":
        autorepeat_stop(datadict, descr.key)
        _LOGGER.info("Stopping mode 8 loop by disabling mode 8")
        datadict["remotecontrol_current_pushmode_power"] = None
        datadict["remotecontrol_current_pv_power_limit"] = None
        return {
            "action": WRITE_MULTI_MODBUS,
            "register": 0xA0,
            "data": [
                (
                    "remotecontrol_power_control_mode",
                    "Disabled",
                ),
            ],
        }
    # Save current control values to allow loop filtering
    datadict["remotecontrol_current_pushmode_power"] = pushmode_power
    datadict["remotecontrol_current_pv_power_limit"] = pvlimit
    _LOGGER.debug("Evaluated remotecontrol_mode8_trigger: corrected/clamped values: %s", res)
    return {"action": WRITE_MULTI_MODBUS, "data": res}


def value_function_byteswapserial(initval: str, descr: Any, datadict: dict[str, Any]) -> str:
    if initval and not initval.startswith(("M", "X")):
        preswap = initval
        swapped = ""
        for pos in range(0, len(preswap), 2):
            swapped += preswap[pos + 1] + preswap[pos]
        return swapped
    return initval


def valuefunction_firmware_g3(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return f"3.{initval}"


def valuefunction_firmware_g4(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return f"1.{initval}"


def value_function_remotecontrol_autorepeat_remaining(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    mode_1to7 = autorepeat_remaining(datadict, "remotecontrol_trigger", time())
    mode_8to9 = autorepeat_remaining(datadict, "powercontrolmode8_trigger", time())
    return max(mode_1to7, mode_8to9)


def value_function_remotecontrol_current_pushmode_power(initval: int, descr: Any, datadict: dict[str, Any]) -> Any:
    # do not convert to int(); None is a valid value and is returned if VPP is inactive
    return datadict.get(descr.key, 0)


def value_function_remotecontrol_current_pv_power_limit(initval: int, descr: Any, datadict: dict[str, Any]) -> Any:
    # do not convert to int(); None is a valid value and is returned if VPP is inactive
    return datadict.get(descr.key, 0)


def value_function_battery_power_charge(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    return int(datadict.get("battery_1_power_charge", 0)) + int(datadict.get("battery_2_power_charge", 0))


def value_function_hardware_version_g1(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen1"


def value_function_hardware_version_g2(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen2"


def value_function_hardware_version_g3(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen3"


def value_function_hardware_version_g4(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen4"


def value_function_hardware_version_g5(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen5"


def value_function_hardware_version_g6(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen6"


def value_function_measured_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Load house to grid feed-in power from the primary meter source"""
    # Determine the source sensor, which must be the first entry in depends_on
    depends_on: list[str] | None = getattr(descr, "depends_on", None)
    if depends_on is None:
        return 0
    source = depends_on[0]

    # Read the source value and apply optional gain/offset correction to the
    # raw value to account for CT inaccuracies
    return value_function_gain_offset(datadict.get(source), descr, datadict)


def value_function_select_measured_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Determine which meter represents the house to grid feed-in power"""
    # Meter choice depends on whether an external generator is present
    generator_mode = datadict.get("generator_control", "Disabled")
    if generator_mode == "Disabled":
        # Meter 1 represents power to grid if no generator
        measured_power = datadict.get("meter_1_measured_power", 0)
    else:
        # Otherwise meter 2 is power from grid
        measured_power = 0 - datadict.get("meter_2_measured_power", 0)
    # Apply any gain/offset scaling to account for CT inaccuracies
    return value_function_gain_offset(measured_power, descr, datadict)


def value_function_select_generator_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Determine which meter represents the generator to house power"""
    generator_mode = datadict.get("generator_control", "Disabled")
    if generator_mode == "Disabled":
        # When there is no external generator mode, Meter 2 represents power from external source.
        return int(datadict.get("meter_2_measured_power", 0))
    # Otherwise meter 1 is combined power to external/grid, and meter 2 is power from grid
    power_export_total = int(datadict.get("meter_1_measured_power", 0))
    power_export_grid = value_function_gain_offset(0 - datadict.get("meter_2_measured_power", 0), descr, datadict)
    return power_export_grid - power_export_total  # = power_import_generator


def _meter_select_grid_energy(export: bool, range: str, datadict: dict[str, Any]) -> float | None:
    """Determine which meter represents the selected grid energy source"""
    generator_mode = datadict.get("generator_control", "Disabled")
    if generator_mode == "Disabled":
        # Meter 1 represents grid energy if no generator
        grid_source = datadict.get("meter_1_" + ("export_" if export else "import_") + range)
    else:
        # Otherwise meter 2 is grid energy, but direction reversed
        grid_source = datadict.get("meter_2_" + ("export_" if not export else "import_") + range)
    if grid_source is None:
        return None
    return float(grid_source)


def value_function_meter_select_grid_export_today(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_grid_energy(True, "today", datadict)


def value_function_meter_select_grid_import_today(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_grid_energy(False, "today", datadict)


def value_function_meter_select_grid_export_total(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_grid_energy(True, "total", datadict)


def value_function_meter_select_grid_import_total(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_grid_energy(False, "total", datadict)


def _meter_select_generator_energy(export: bool, range: str, descr: Any, datadict: dict[str, Any]) -> float | None:
    """Determine which meter represents the selected generator energy source"""
    generator_mode = datadict.get("generator_control", "Disabled")
    if generator_mode == "Disabled":
        # When there is no external generator mode, Meter 2 represents generator energy
        meter_source = datadict.get("meter_2_" + ("export_" if export else "import_") + range)
        if meter_source is None:
            return None
        return float(meter_source)
    # Otherwise meter 1 is combined generator/grid energy, and meter 2 is the grid but
    # with direction reversed. Generator energy is difference.
    grid_source = datadict.get("meter_2_" + ("export_" if not export else "import_") + range)
    combined_source = datadict.get("meter_1_" + ("export_" if export else "import_") + range)
    if grid_source is None or combined_source is None:
        return None
    generator_energy = float(combined_source) - float(grid_source)
    if grid_source == 0 or combined_source == 0:
        # If this could be a sensor reset cycle, return calculated value directly.
        return generator_energy
    # Otherwise don't allow the value to drop (there might be small fluctuations due to jitter
    # between measurements)
    return max(generator_energy, float(datadict.get(descr.key, 0)))


def value_function_meter_select_generator_export_today(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_generator_energy(True, "today", descr, datadict)


def value_function_meter_select_generator_import_today(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_generator_energy(False, "today", descr, datadict)


def value_function_meter_select_generator_export_total(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_generator_energy(True, "total", descr, datadict)


def value_function_meter_select_generator_import_total(initval: float, descr: Any, datadict: dict[str, Any]) -> float | None:
    return _meter_select_generator_energy(False, "total", descr, datadict)


def value_function_house_load(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    inverter_power = int(datadict.get("inverter_power", 0))
    measured_power = int(datadict.get("measured_power", 0))
    generator_power = int(datadict.get("generator_power", 0))
    result = inverter_power - measured_power + generator_power
    _LOGGER.debug(
        "[HOUSE_LOAD] Calculation: inverter_power=%sW measured_power=%sW generator_power=%sW result=%sW meter_1_direction=%s",
        inverter_power,
        measured_power,
        generator_power,
        result,
        datadict.get("meter_1_direction", "unknown"),
    )

    return result


def value_function_house_load_alt(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    pv_power_total = int(datadict.get("pv_power_total", 0))
    battery_power_charge = int(datadict.get("battery_power_charge", 0))
    measured_power = int(datadict.get("measured_power", 0))
    generator_power = int(datadict.get("generator_power", 0))
    result = pv_power_total - battery_power_charge - measured_power + generator_power
    _LOGGER.debug(
        "[HOUSE_LOAD_ALT] Calculation: pv_power_total=%sW battery_power_charge=%sW measured_power=%sW (generator_power=%sW) result=%sW",
        pv_power_total,
        battery_power_charge,
        measured_power,
        generator_power,
        result,
    )
    return result


def value_function_inverter_power_x3(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    return int(datadict.get("inverter_power_l1", 0)) + int(datadict.get("inverter_power_l2", 0)) + int(datadict.get("inverter_power_l3", 0))


def value_function_pm_total_inverter_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total inverter power in parallel mode (sum of all phases)."""
    l1_power: int | float = datadict.get("pm_activepower_l1") or 0
    l2_power: int | float = datadict.get("pm_activepower_l2") or 0
    l3_power: int | float = datadict.get("pm_activepower_l3") or 0

    return int(l1_power + l2_power + l3_power)


def value_function_pm_total_pv_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total PV power in parallel mode (sum of all inverters)."""
    # If total power is known, use that
    pv_power_total: int | float | None = datadict.get("pm_pv_power_total")
    if pv_power_total is not None:
        return int(pv_power_total)
    # Otherwise try to calculate sum from individuals
    pv_power_1: int | float = datadict.get("pm_pv_power_1") or 0
    pv_power_2: int | float = datadict.get("pm_pv_power_2") or 0
    return int(pv_power_1 + pv_power_2)


def value_function_pm_total_house_load(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """
    Calculate total house load in parallel mode with delta correction.

    Why?
    SolaX inverters underreport the inverter power measurement during remote
    control. For example: This shows up as higher house load during battery
    charging from the grid. We can use the physics method to correct for this.

    How?
    We use two methods and apply correction during remote control. The two
    calculations allow us to normalize the inflaction by taking the midpoint
    of the delta:

    1. Inverter method: pm_power - grid_power
       (can be inflated during RC)
    2. Physics method: pv_power - grid_power - battery_power
       (energy conservation)

    During remote control, if the two methods differ by < 25%, split the difference
    to compensate for inverter measurement inflation.
    """
    # Get raw sensor values
    pm_inverter_power: int | float = datadict.get("pm_total_inverter_power", 0)
    grid_power: int | float = datadict.get("measured_power", 0)
    pv_power: int | float = datadict.get("pm_total_pv_power", 0)
    battery_power: int | float = datadict.get("pm_battery_power_charge", 0)
    # Note: pm_battery_power_charge represents grid-to-battery charging only
    # It does NOT include PV contribution to battery charging

    # Method 1: Inverter-based calculation (inverter perspective)
    inverter_method = pm_inverter_power - grid_power

    # Method 2: Physics-based calculation (energy conservation: PV - Grid - Battery_from_grid = House)
    # Since battery_power is grid-to-battery only, this correctly calculates house load
    physics_method = pv_power - grid_power - battery_power

    # Apply delta correction during remote control if delta is reasonable (< 25%)
    rc_active = datadict.get("remotecontrol_active_power", 0)
    correction_ready = all(key in datadict for key in ("pm_total_pv_power", "pm_battery_power_charge", "remotecontrol_active_power"))
    if correction_ready and rc_active != 0 and inverter_method != 0:
        delta = physics_method - inverter_method

        # Only apply if delta < 25% (large deltas indicate transition states)
        if abs(delta) <= abs(inverter_method) * 0.25:
            # Split the difference between the two methods
            return inverter_method - (delta / 2)

    # Default: use inverter method
    return inverter_method


def value_function_pm_total_reactive_or_apparentpower(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total reactive power in parallel mode (sum of all phases)."""
    return int(
        datadict.get("pm_reactive_or_apparentpower_l1", 0)
        + datadict.get("pm_reactive_or_apparentpower_l2", 0)
        + datadict.get("pm_reactive_or_apparentpower_l3", 0)
    )


def value_function_pm_total_inverter_current(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total inverter current in parallel mode (sum of all phases)."""
    return int(datadict.get("pm__current_l1", 0)) + int(datadict.get("pm__current_l2", 0)) + int(datadict.get("pm__current_l3", 0))


def value_function_pm_total_pv_current(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total PV current in parallel mode (sum of all PV inputs)."""
    pv_current_1: int | float | None = datadict.get("pm_pv_current_1", 0)
    pv_current_2: int | float | None = datadict.get("pm_pv_current_2", 0)

    # Handle None values from overflow protection
    if pv_current_1 is None:
        pv_current_1 = 0
    if pv_current_2 is None:
        pv_current_2 = 0

    return int(pv_current_1 + pv_current_2)


def _positive_input(data: dict[str, Any], key: str) -> bool:
    value = data.get(key)
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def battery_capacity_dependencies(data: dict[str, Any], active: set[str]) -> tuple[set[str], set[str]]:
    """Use the total SoC alone, otherwise require every configured battery."""
    if _positive_input(data, "battery_total_capacity_charge"):
        return {"battery_total_capacity_charge"}, set()
    required = active.intersection({"battery_1_capacity_charge", "battery_2_capacity_charge"})
    if not required:
        required = {"battery_total_capacity_charge"}
    capacities = {"bms_battery_capacity", "bms_2_battery_capacity"}
    optional = capacities if len(required) == 2 and all(_positive_input(data, key) for key in capacities | required) else set()
    return required, optional


def _bms_charge_dependencies(
    data: dict[str, Any], active: set[str], voltage: str, current: str, peer_voltage: str | None = None
) -> tuple[set[str], set[str]]:
    """Keep the current fallback's peer voltage in the accepted-input lease."""
    required = {voltage}
    if data.get(current) is not None:
        required.add(current)
    else:
        required.add("battery_charge_max_current")
        if peer_voltage is not None and peer_voltage in active:
            required.add(peer_voltage)
    return required, set()


def bms_charge_dependencies(data: dict[str, Any], active: set[str]) -> tuple[set[str], set[str]]:
    return _bms_charge_dependencies(data, active, "battery_voltage_charge", "bms_charge_max_current")


def bms_1_charge_dependencies(data: dict[str, Any], active: set[str]) -> tuple[set[str], set[str]]:
    return _bms_charge_dependencies(data, active, "battery_1_voltage_charge", "bms_charge_max_current", "battery_2_voltage_charge")


def bms_2_charge_dependencies(data: dict[str, Any], active: set[str]) -> tuple[set[str], set[str]]:
    return _bms_charge_dependencies(data, active, "battery_2_voltage_charge", "bms_2_charge_max_current", "battery_1_voltage_charge")


def value_function_battery_capacity_gen5(initval: int, descr: Any, datadict: dict[str, Any]) -> int | None:
    # This will attempt to select between multiple sensors based on which have a
    # value. This assumes that real batteries will never report a value of 0% SoC,
    # which is considered reasonable as the batteries have a lower usable limit.
    # Check if total SoC has a sane value, if so return that
    total_soc: int | float = datadict.get("battery_total_capacity_charge", 0)
    if total_soc > 0:
        return int(total_soc)
    # Otherwise try to use the correct battery capacity field
    bat1_soc: int | float = datadict.get("battery_1_capacity_charge", 0)
    bat2_soc: int | float = datadict.get("battery_2_capacity_charge", 0)
    # If both available, try to work out combined SoC based on capacity
    if bat1_soc > 0 and bat2_soc > 0:
        # Check if we know the total capacity of each battery
        bat1_capacity = datadict.get("bms_battery_capacity", 0)
        bat2_capacity = datadict.get("bms_2_battery_capacity", 0)
        if bat1_capacity <= 0 or bat2_capacity <= 0:
            return int(min(bat1_soc, bat2_soc))
        try:
            # If capacity is known, sum SoC %ages relative to their fraction of
            # the total capacity
            total_capacity = bat1_capacity + bat2_capacity
            return int((bat1_soc * bat1_capacity + bat2_soc * bat2_capacity) / total_capacity)
        except (TypeError, ValueError, ZeroDivisionError):
            # One or both capacities are unknown, so just use min of available as
            # we don't know have sufficient information to compare the two SoCs
            return int(min(bat1_soc, bat2_soc))
    # Otherwise try to use whichever individual battery is available
    if bat1_soc > 0:
        return int(bat1_soc)  # batt 1 available, use that
    if bat2_soc > 0:
        return int(bat2_soc)  # batt 2 available, use that
    # Neither available, so value is unknown.
    return None


def value_function_remaining_battery_capacity(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    # Sum BMS reported capacities to get total available
    bat1_capacity: int | float = datadict.get("bms_battery_capacity", 0)
    bat2_capacity: int | float = datadict.get("bms_2_battery_capacity", 0)
    # Check if we have a chargeable capacity sensor
    chargeable_capacity: int | float = datadict.get("chargeable_battery_capacity", -1)
    if chargeable_capacity >= 0:
        # If so, remaining capacity is total less chargeable (clamp to strictly non-negative)
        return max(bat1_capacity + bat2_capacity - chargeable_capacity, 0)
    # Otherwise base value on per-battery nominal capacity and SoC %. We do not account for SoH
    # as this is an approximation and SoH sensors may be unavailable.
    bat1_soc = float(datadict.get("battery_1_capacity_charge", 0)) / 100.0
    bat2_soc = float(datadict.get("battery_2_capacity_charge", 0)) / 100.0
    return bat1_capacity * bat1_soc + bat2_capacity * bat2_soc


def value_function_software_version_g2(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    # AC/HYBRID GEN2: split registers hold raw minor versions with a fixed major of 2
    return f"DSP v2.{datadict.get('firmware_dsp_minor')} ARM v2.{datadict.get('firmware_arm_minor')}"


def value_function_firmware_major_default(val: Any, default: int) -> Any:
    return default if val in (None, 0, "0") else val


def value_function_software_version_g3(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return (
        f"DSP v{value_function_firmware_major_default(datadict.get('firmware_dsp_major'), 3)}."
        f"{value_str_default(datadict.get('firmware_dsp_minor'), '??'):>02} "
        f"ARM v{value_function_firmware_major_default(datadict.get('firmware_arm_major'), 3)}."
        f"{value_str_default(datadict.get('firmware_arm_minor'), '??'):>02}"
    )


def value_function_modbus_protocol_version(datadict: dict[str, Any]) -> int:
    try:
        return int(datadict.get("modbus_protocol_version") or 0)
    except (TypeError, ValueError):
        return 0


def value_function_software_version_mic(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    """MIC firmware version. firmware_dsp / firmware_arm hold the full version ÷100 encoded.

    GEN1 — 0x33D/0x33E   GEN2 — 0x352/0x353 (+ 0x354 ARM boot, ÷100)   GEN4 — 0x394/0x390
    Example (X3-MIC/PRO-G2): 136 → "DSP 1.36 ARM 1.36-1.00", matching SolaX Cloud.
    """
    dsp = datadict.get("firmware_dsp") or 0
    arm = datadict.get("firmware_arm") or 0
    dsp_str = f"{dsp // 100}.{dsp % 100:02d}" if dsp else "?.??"
    arm_str = f"{arm // 100}.{arm % 100:02d}" if arm else "?.??"
    arm_boot = datadict.get("firmware_arm_boot")
    if arm_boot is not None:
        arm_str += f"-{arm_boot // 100}.{arm_boot % 100:02d}"  # 0x354 is ÷100 encoded
    return f"DSP {dsp_str} ARM {arm_str}"


def value_function_software_version_hybrid_legacy(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    """AC/HYBRID with modbus protocol < 100: version is major.minor from split registers.

    DSP = firmware_dsp_major (0x7F) . firmware_dsp_minor (0x7D)
    ARM = firmware_arm_major (0x80) . firmware_arm_minor (0x83), boot suffix from
          bootloader_version (0x84, raw minor) — e.g. "ARM 1.58-1.15" (SolaX Cloud).
    """
    dsp_maj = datadict.get("firmware_dsp_major")
    dsp_min = datadict.get("firmware_dsp_minor")
    arm_maj = datadict.get("firmware_arm_major")
    arm_min = datadict.get("firmware_arm_minor")
    dsp_str = f"{dsp_maj}.{dsp_min:02d}" if dsp_maj is not None and dsp_min is not None else "?.??"
    arm_str = f"{arm_maj}.{arm_min:02d}" if arm_maj is not None and arm_min is not None else "?.??"
    arm_boot = datadict.get("bootloader_version")
    if arm_maj is not None and arm_boot is not None:
        arm_str += f"-{arm_maj}.{arm_boot:02d}"
    return f"DSP {dsp_str} ARM {arm_str}"


def value_function_software_version_hybrid_full(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    """AC/HYBRID with modbus protocol >= 100: full version ÷100 from combined registers.

    DSP = firmware_dsp (0x7B), ARM = firmware_arm (0x7C), both ÷100 encoded.
    ARM boot suffix from firmware_arm_major (0x80) + bootloader_version (0x84, raw minor).
    """
    dsp = datadict.get("firmware_dsp")
    arm = datadict.get("firmware_arm")
    dsp_str = f"{dsp // 100}.{dsp % 100:02d}" if dsp else "?.??"
    arm_str = f"{arm // 100}.{arm % 100:02d}" if arm else "?.??"
    arm_maj = datadict.get("firmware_arm_major")
    arm_boot = datadict.get("bootloader_version")
    if arm_maj is not None and arm_boot is not None:
        arm_str += f"-{arm_maj}.{arm_boot:02d}"
    return f"DSP {dsp_str} ARM {arm_str}"


def value_function_software_version(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    """AC/HYBRID dispatcher: pick the full or legacy formatter by modbus protocol version.

    Protocol >= 100 exposes the combined full-version registers (0x7B/0x7C); older
    firmware only has the split major/minor registers.
    """
    proto = datadict.get("modbus_protocol_version") or 0
    if proto >= 100 and datadict.get("firmware_dsp") is not None:
        return value_function_software_version_hybrid_full(initval, descr, datadict)
    return value_function_software_version_hybrid_legacy(initval, descr, datadict)


def value_function_battery_voltage_cell_difference(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    return float(datadict.get("cell_voltage_high", 0)) - float(datadict.get("cell_voltage_low", 0))


def value_function_bms_max_charge(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate maximum charge power for Battery 1 sensors."""
    batt_v1 = datadict.get("battery_voltage_charge", None) or 0
    batt_a1 = datadict.get("bms_charge_max_current", None)
    if batt_a1 is None:
        # If BMS sensor is unavailable, fail back to total charge current
        batt_a1 = datadict.get("battery_charge_max_current", 20)
    # Calculate battery 1 max charge power
    return int(batt_v1 * batt_a1)


def value_function_bms_1_max_charge(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate maximum charge power for Battery 1 sensors."""
    batt_v1 = datadict.get("battery_1_voltage_charge", None) or 0
    batt_a1 = datadict.get("bms_charge_max_current", None)
    if batt_a1 is None:
        # If BMS sensor is unavailable, fail back to total charge current
        batt_at = datadict.get("battery_charge_max_current", 20)
        # Note if we have two batteries (battery 2 has voltage) then total
        # is split equally across both batteries.
        batt_v2 = datadict.get("battery_2_voltage_charge", None)
        if batt_v2 is None or batt_v2 <= 0:
            batt_a1 = batt_at
        else:
            batt_a1 = batt_at / 2
    # Calculate battery 1 max charge power
    return int(batt_v1 * batt_a1)


def value_function_bms_2_max_charge(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate maximum charge power for Battery 1 sensors."""
    batt_v2 = datadict.get("battery_2_voltage_charge", None) or 0
    batt_a2 = datadict.get("bms_2_charge_max_current", None)
    if batt_a2 is None:
        # If BMS sensor is unavailable, fail back to total charge current
        batt_at = datadict.get("battery_charge_max_current", 20)
        # Note if we have two batteries (battery 1 has voltage) then total
        # is split equally across both batteries.
        batt_v1 = datadict.get("battery_1_voltage_charge", None)
        if batt_v1 is None or batt_v1 <= 0:
            batt_a2 = batt_at
        else:
            batt_a2 = batt_at / 2
    # Calculate battery 2 max charge power
    return int(batt_v2 * batt_a2)


# ================================= Button Declarations ============================================================

BUTTON_TYPES: Sequence["SolaxModbusButtonEntityDescription"] = [
    SolaxModbusButtonEntityDescription(
        name="Sync RTC",
        key="sync_rtc",
        register=0x00,
        allowedtypes=AC | HYBRID,
        write_method=WRITE_MULTI_MODBUS,
        icon="mdi:home-clock",
        value_function=value_function_sync_rtc,
    ),
    SolaxModbusButtonEntityDescription(
        name="Remote Control Trigger (mode 1-7)",
        key="remotecontrol_trigger",
        register=0x7C,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        write_method=WRITE_MULTI_MODBUS,
        icon="mdi:battery-clock",
        value_function=autorepeat_function_remotecontrol_recompute,
        autorepeat="remotecontrol_autorepeat_duration",
        depends_on=["battery_capacity", "measured_power"],
        autorepeat_control="remotecontrol_power_control",
        autorepeat_dependencies=(
            "parallel_setting",
            "selfuse_discharge_min_soc",
            "export_control_user_limit",
        ),
        autorepeat_optional_dependencies=(
            "measured_power_l1",
            "measured_power_l2",
            "measured_power_l3",
            "grid_voltage_l1",
            "grid_voltage_l2",
            "grid_voltage_l3",
            "generator_power",
        ),
        autorepeat_parallel_dependencies={
            "Free": ("pv_power_total", "inverter_power", "battery_power_charge", "house_load"),
            "Master": ("pm_total_pv_power", "pm_total_inverter_power", "pm_battery_power_charge", "pm_total_house_load"),
        },
        autorepeat_cadence=("measured_power", "pv_power_total", "inverter_power", "pm_total_inverter_power"),
    ),
    SolaxModbusButtonEntityDescription(
        name="Power Control Mode Trigger (mode 8/9)",
        key="powercontrolmode8_trigger",
        register=0xA0,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        write_method=WRITE_MULTI_MODBUS,
        icon="mdi:battery-clock",
        value_function=autorepeat_function_powercontrolmode8_recompute,
        autorepeat="remotecontrol_autorepeat_duration",
        depends_on=["battery_capacity", "measured_power"],
        autorepeat_control="remotecontrol_power_control_mode",
        autorepeat_dependencies=(
            "parallel_setting",
            "selfuse_discharge_min_soc",
            "battery_charge_upper_soc",
            "export_control_user_limit",
        ),
        autorepeat_optional_dependencies=(
            "generator_power",
            "battery_max_charge_power",
            "bms_max_charge",
            "bms_2_max_charge",
        ),
        autorepeat_parallel_dependencies={
            "Free": (
                "inverter_power",
                "pv_power_total",
                "battery_power_charge",
                "house_load",
                "house_load_alt",
                "battery_charge_max_current",
                "inverter_power_type",
            ),
            "Master": ("pm_charge_power_limit", "pm_total_pv_power", "pm_total_inverter_power", "pm_battery_power_charge", "pm_total_house_load"),
        },
        autorepeat_cadence=("measured_power", "pv_power_total", "inverter_power", "battery_power_charge"),
    ),
    SolaxModbusButtonEntityDescription(
        name="System On",
        key="system_on",
        register=0x1C,
        command=1,
        allowedtypes=AC | HYBRID,
        icon="mdi:power-on",
    ),
    SolaxModbusButtonEntityDescription(
        name="System Off",
        key="system_off",
        register=0x1C,
        command=0,
        allowedtypes=AC | HYBRID,
        icon="mdi:power-off",
    ),
    SolaxModbusButtonEntityDescription(
        name="Battery Awaken",
        key="battery_awaken",
        register=0x56,
        command=1,
        allowedtypes=AC | HYBRID,
        entity_registry_enabled_default=False,
        icon="mdi:battery-alert-variant",
    ),
    SolaxModbusButtonEntityDescription(
        name="Grid Export",
        key="grid_export",
        register=0x51,
        icon="mdi:home-export-outline",
        command=1,
        allowedtypes=AC | HYBRID | GEN3,
        entity_category=EntityCategory.CONFIG,
    ),
    #####
    #
    # Air Boost Mini MIC
    #
    #####
    SolaxModbusButtonEntityDescription(
        name="Sync RTC",
        key="sync_rtc",
        register=0x1015,
        allowedtypes=MIC,
        write_method=WRITE_MULTI_MODBUS,
        icon="mdi:home-clock",
        value_function=value_function_sync_rtc,
    ),
    SolaxModbusButtonEntityDescription(
        name="Lock Settings",
        key="lock_settings",
        register=0x600,
        command=0,
        allowedtypes=MIC | GEN | X3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:lock",
    ),
    SolaxModbusButtonEntityDescription(
        name="Unlock Advanced Settings",
        key="unlock_advanced_settings",
        register=0x600,
        command=6868,
        allowedtypes=MIC | GEN | X3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:lock-open-variant",
    ),
    SolaxModbusButtonEntityDescription(
        name="Lock Settings",
        key="lock_settings",
        register=0x600,
        command=0,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:lock",
    ),
    SolaxModbusButtonEntityDescription(
        name="Unlock Advanced Settings",
        key="unlock_advanced_settings",
        register=0x600,
        command=6868,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:lock-open-variant",
    ),
    SolaxModbusButtonEntityDescription(
        name="System On",
        key="system_on",
        register=0x610,
        command=1,
        allowedtypes=MIC | X3,
        icon="mdi:power-on",
    ),
    SolaxModbusButtonEntityDescription(
        name="System Off",
        key="system_off",
        register=0x610,
        command=0,
        allowedtypes=MIC | X3,
        icon="mdi:power-off",
    ),
    SolaxModbusButtonEntityDescription(
        name="System On",
        key="system_on",
        register=0x690,
        command=1,
        allowedtypes=MIC | GEN4 | X1,
        icon="mdi:power-on",
    ),
    SolaxModbusButtonEntityDescription(
        name="System Off",
        key="system_off",
        register=0x690,
        command=0,
        allowedtypes=MIC | GEN4 | X1,
        icon="mdi:power-off",
    ),
]

# ================================= Number Declarations ============================================================

MAX_CURRENTS: list[tuple[str, int | float]] = [
    ("L30E", 100),  # Gen2 X1 SK-TL
    ("U30", 50),  # Gen2 X1 SK-SU
    ("L37E", 100),  # Gen2 X1 SK-TL
    ("U37", 50),  # Gen2 X1 SK-SU
    ("L50E", 100),  # Gen2 X1 SK-TL
    ("U50", 50),  # Gen2 X1 SK-SU
    ("F3D", 35),  # RetroFit X3
    ("F3E", 25),  # RetroFit X3
    ("H3DE", 25),  # Gen3 X3 might need changing?
    ("H3E", 25),  # Gen3 X3
    ("H3LE", 25),  # Gen3 X3
    ("H3PE", 25),  # Gen3 X3 might need changing?
    ("H3UE", 25),  # Gen3 X3
    ("H43", 30),  # Gen4 X1 3 / 3.7kW
    ("H450", 30),  # Gen4 X1 5kW
    ("H449", 30),  # Gen4 X1 5kW
    ("H460", 30),  # Gen4 X1 6kW
    ("H475", 30),  # Gen4 X1 7.5kW
    ("PRE", 30),  # Gen4 X1 RetroFit
    ("PRI", 30),  # Gen3 X1 FIT
    ("H53", 50),  # Gen5 X1-IES
    ("H55", 50),  # Gen5 X1-IES
    ("H56", 50),  # Gen5 X1-IES
    ("H58", 50),  # Gen5 X1-IES
    ("10M", 50),  # Gen6 X1-VAST
    ("F34", 30),  # Gen4 X3 RetroFit
    ("63110", 30),  # Gen4 X3 TIGO
    ("H31", 30),  # Gen4 X3 TIGO
    ("H34A", 30),  # Gen4 X3 A
    ("H34B", 30),  # Gen4 X3 B
    ("H34C", 30),  # Gen4 X3 C
    ("H34T", 25),  # Gen4 X3 T
    ("H35A", 50),  # Gen5 X3-IES A
    ("P35A", 50),  # Gen5 X3-IES P
    ("H35F", 50),  # Gen5 X3-IES F
    ("P35G", 50),  # Gen5 X3-IES G
    ("H3BC", 60),  # Gen5 X3 Ultra C
    ("H3BD", 60),  # Gen5 X3 Ultra D
    ("H3BF", 60),  # Gen5 X3 Ultra F
    ("H3BG", 60),  # Gen5 X3 Ultra G
    ("10K", 50),  # Gen6 X3-Pro-G4
    ("8021", 160),  # X3-Aelio #1555: 160 A = 80 A x 2 battery ports
    ### All known Inverters added
]

MAX_EXPORT: list[tuple[str, int | float]] = [
    ("L30E", 3000),  # Gen2 X1 SK-TL
    ("U30", 3000),  # Gen2 X1 SK-SU
    ("L37E", 3700),  # Gen2 X1 SK-TL
    ("U37", 3700),  # Gen2 X1 SK-SU
    ("L50E", 4600),  # Gen2 X1 SK-TL
    ("U50", 4600),  # Gen2 X1 SK-SU
    ("H1E30", 5000),  # Gen3 X1
    ("H1E37", 5000),  # Gen3 X1
    ("H1E46", 6000),  # Gen3 X1
    ("H1E5", 6000),  # Gen3 X1
    ("H1I30", 5000),  # Gen3 X1
    ("H1I37", 5000),  # Gen3 X1
    ("H1I46", 6000),  # Gen3 X1
    ("H1I5", 6000),  # Gen3 X1
    ("HCC30", 5000),  # Gen3 X1
    ("HCC37", 5000),  # Gen3 X1
    ("HCC46", 6000),  # Gen3 X1
    ("HCC5", 6000),  # Gen3 X1
    ("HUE30", 5000),  # Gen3 X1
    ("HUE37", 5000),  # Gen3 X1
    ("HUE46", 6000),  # Gen3 X1
    ("HUE5", 6000),  # Gen3 X1
    ("XRE30", 5000),  # Gen3 X1
    ("XRE37", 5000),  # Gen3 X1
    ("XRE46", 6000),  # Gen3 X1
    ("XRE5", 6000),  # Gen3 X1
    ("F3D6", 9000),  # RetroFit X3
    ("F3D8", 12000),  # RetroFit X3
    ("F3D10", 15000),  # RetroFit X3
    ("F3D15", 16500),  # RetroFit X3
    ("F3E6", 9000),  # RetroFit X3
    ("F3E8", 12000),  # RetroFit X3
    ("F3E10", 15000),  # RetroFit X3
    ("F3E15", 16500),  # RetroFit X3
    ("H3DE05", 10000),  # Gen3 X3
    ("H3DE06", 12000),  # Gen3 X3
    ("H3DE08", 14000),  # Gen3 X3
    ("H3DE10", 15000),  # Gen3 X3
    ("H3E05", 10000),  # Gen3 X3
    ("H3E06", 12000),  # Gen3 X3
    ("H3E08", 14000),  # Gen3 X3
    ("H3E10", 15000),  # Gen3 X3
    ("H3LE05", 10000),  # Gen3 X3
    ("H3LE06", 12000),  # Gen3 X3
    ("H3LE08", 14000),  # Gen3 X3
    ("H3LE10", 15000),  # Gen3 X3
    ("H3PE05", 10000),  # Gen3 X3
    ("H3PE06", 12000),  # Gen3 X3
    ("H3PE08", 14000),  # Gen3 X3
    ("H3PE10", 15000),  # Gen3 X3
    ("H3UE05", 10000),  # Gen3 X3
    ("H3UE06", 12000),  # Gen3 X3
    ("H3UE08", 14000),  # Gen3 X3
    ("H3UE10", 15000),  # Gen3 X3
    ("63110", 10000),  # Gen4 X3 TIGO
    ("H310", 15000),  # Gen4 X3 TIGO
    ("H312", 15000),  # Gen4 X3 TIGO
    ("H315", 16500),  # Gen4 X3 TIGO
    ("H430", 6300),  # Gen4 X1 3kW?
    ("H437", 7300),  # Gen4 X1 3.7kW
    ("H449", 9200),  # Gen4 X1 5kW
    ("H450", 9200),  # Gen4 X1 5kW
    ("H460", 9200),  # Gen4 X1 6kW
    ("H475", 9200),  # Gen4 X1 7.5kW
    ("PRE5", 9200),  # Gen4 X1 RetroFit 5kW
    ("PRI5", 9200),  # Gen3 X1 FIT 5kW
    ("F34", 10000),  # Gen4 X3 RetroFit
    ("H34A05", 7500),  # Gen4 X3 A
    ("H34A06", 6000),  # Gen4 X3 A
    ("H34A08", 12000),  # Gen4 X3 A
    ("H34A10", 15000),  # Gen4 X3 A
    ("H34A12", 15000),  # Gen4 X3 A
    ("H34A15", 16500),  # Gen4 X3 A
    ("H34B05", 7500),  # Gen4 X3 B
    ("H34B08", 12000),  # Gen4 X3 B
    ("H34B10", 15000),  # Gen4 X3 B
    ("H34B12", 15000),  # Gen4 X3 B
    ("H34B15", 16500),  # Gen4 X3 B
    ("H34C05", 7500),  # Gen4 X3 C
    ("H34C06", 6000),  # Gen4 X3 C
    ("H34C08", 12000),  # Gen4 X3 C
    ("H34C10", 15000),  # Gen4 X3 C
    ("H34C12", 15000),  # Gen4 X3 C
    ("H34C15", 16500),  # Gen4 X3 C
    ("H34T05", 7500),  # Gen4 X3 T
    ("H34T08", 12000),  # Gen4 X3 T
    ("H34T10", 15000),  # Gen4 X3 T
    ("H34T12", 15000),  # Gen4 X3 T
    ("H34T15", 16500),  # Gen4 X3 T
    ("H35A04", 4000),  # Gen5 X3-IES A
    ("H35A05", 5000),  # Gen5 X3-IES A
    ("H35A06", 6000),  # Gen5 X3-IES A
    ("H35A08", 8000),  # Gen5 X3-IES A
    ("H35A10", 10000),  # Gen5 X3-IES A
    ("H35A12", 12000),  # Gen5 X3-IES A
    ("H35A15", 15000),  # Gen5 X3-IES A
    ("P35A04", 4000),  # Gen5 X3-IES P
    ("P35A05", 5000),  # Gen5 X3-IES P
    ("P35A06", 6000),  # Gen5 X3-IES P
    ("P35A08", 8000),  # Gen5 X3-IES P
    ("P35A10", 10000),  # Gen5 X3-IES P
    ("P35A12", 12000),  # Gen5 X3-IES P
    ("P35A15", 15000),  # Gen5 X3-IES P
    ("H35F04", 4000),  # Gen5 X3-IES F
    ("H35F05", 5000),  # Gen5 X3-IES F
    ("H35F06", 6000),  # Gen5 X3-IES F
    ("H35F08", 8000),  # Gen5 X3-IES F
    ("H35F10", 10000),  # Gen5 X3-IES F
    ("H35F12", 12000),  # Gen5 X3-IES F
    ("H35F15", 15000),  # Gen5 X3-IES F
    ("P35G04", 4000),  # Gen5 X3-IES G
    ("P35G05", 5000),  # Gen5 X3-IES G
    ("P35G06", 6000),  # Gen5 X3-IES G
    ("P35G08", 8000),  # Gen5 X3-IES G
    ("P35G10", 10000),  # Gen5 X3-IES G
    ("P35G12", 12000),  # Gen5 X3-IES G
    ("P35G15", 15000),  # Gen5 X3-IES G
    ("H3BC15", 15000),  # Gen5 X3 Ultra C
    ("H3BC19", 19999),  # Gen5 X3 Ultra C
    ("H3BC20", 20000),  # Gen5 X3 Ultra C
    ("H3BC25", 25000),  # Gen5 X3 Ultra C
    ("H3BC30", 30000),  # Gen5 X3 Ultra C
    ("H3BD15", 15000),  # Gen5 X3 Ultra D
    ("H3BD19", 19999),  # Gen5 X3 Ultra D
    ("H3BD20", 20000),  # Gen5 X3 Ultra D
    ("H3BD25", 25000),  # Gen5 X3 Ultra D
    ("H3BD30", 30000),  # Gen5 X3 Ultra D
    ("H3BF15", 15000),  # Gen5 X3 Ultra F
    ("H3BF19", 19999),  # Gen5 X3 Ultra F
    ("H3BF20", 20000),  # Gen5 X3 Ultra F
    ("H3BF25", 25000),  # Gen5 X3 Ultra F
    ("H3BF30", 30000),  # Gen5 X3 Ultra F
    ("H3BG15", 15000),  # Gen5 X3 Ultra G
    ("H3BG19", 19999),  # Gen5 X3 Ultra G
    ("H3BG20", 20000),  # Gen5 X3 Ultra G
    ("H3BG25", 25000),  # Gen5 X3 Ultra G
    ("H3BG30", 30000),  # Gen5 X3 Ultra G
    ("10K04", 4000),  # Gen6 X3-Pro-G4
    ("10K05", 5000),  # Gen6 X3-Pro-G4
    ("10K06", 6000),  # Gen6 X3-Pro-G4
    ("10K08", 8000),  # Gen6 X3-Pro-G4
    ("10K0A", 10000),  # Gen6 X3-Pro-G4
    ("10K0C", 12000),  # Gen6 X3-Pro-G4
    ("10K0F", 15000),  # Gen6 X3-Pro-G4
    ("8021", 60000),  # X3-Aelio #1555
    ### All known Inverters added
]

CHARGE_SCALE_EXCEPTIONS = [
    ("802", 10),  # assuming all Aelio #1590
    #    ('H1E', 1 ), # more specific entry comes last and wins
]

MIN_SOC: list[tuple[str, int | float]] = [
    ("10M", 0),  # Gen6 X1-VAST allow discharge to 0% per #2187
]

NUMBER_TYPES: Sequence["SolaxModbusNumberEntityDescription"] = [
    ###
    #
    # Data only number types
    #
    ###
    SolaxModbusNumberEntityDescription(
        name="Remote Control Active Power (mode 1)",
        key="remotecontrol_active_power",
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        native_min_value=-30000,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        min_exceptions_minus=MAX_EXPORT,  # negative
        register_data_type=REGISTER_S32,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Reactive Power (mode 1)",
        key="remotecontrol_reactive_power",
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        native_min_value=-4000,
        native_max_value=4000,
        native_step=100,
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=NumberDeviceClass.REACTIVE_POWER,
        initvalue=0,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Duration (mode 1-8)",
        key="remotecontrol_duration",
        register_data_type=REGISTER_U16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:home-clock",
        initvalue=20,  # seconds
        native_min_value=0,
        native_max_value=28800,
        native_step=1,
        fmt="i",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        write_method=WRITE_DATA_LOCAL,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Autorepeat Duration (mode 1-9)",
        key="remotecontrol_autorepeat_duration",
        register_data_type=REGISTER_U16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:home-clock",
        initvalue=0,  # seconds -
        native_min_value=0,
        native_max_value=172800,
        native_step=1,
        fmt="i",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        write_method=WRITE_DATA_LOCAL,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Import Limit (mode 1-9)",
        key="remotecontrol_import_limit",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        # Local mains-connection limit: use the data type's maximum, not the inverter rating.
        native_min_value=0,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=20000,
        register_data_type=REGISTER_S32,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control PV Power Limit (mode 8/9)",
        key="remotecontrol_pv_power_limit",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=30000,
        register_data_type=REGISTER_U32,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Push Mode Power (mode 8/9)",
        key="remotecontrol_push_mode_power_8_9",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=-30000,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        register_data_type=REGISTER_S32,  # positive discharge; negative charge
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Battery Charge Limit (mode 8/9)",
        key="export_first_battery_charge_limit_8_9",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        initvalue=100,
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Target SoC (mode 8/9)",
        key="remotecontrol_target_soc_8_9",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        min_exceptions=MIN_SOC,
        initvalue=95,
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Minimum SoC (mode 8/9)",
        key="remotecontrol_minimum_soc_8_9",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        min_exceptions=MIN_SOC,
        initvalue=10,
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Filter Smoothing Factor (mode 8/9)",
        key="remotecontrol_smoothing_factor",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=1,
        native_max_value=10,
        native_step=1,
        initvalue=DEFAULT_FILTER_SMOOTING_FACTOR,
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Timeout (mode 1-9)",
        key="remotecontrol_timeout",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        native_min_value=0,
        native_max_value=28800,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        initvalue=0,
        icon="mdi:home-clock",
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        fmt="i",
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Config Export Control Limit Readscale",
        key="config_export_control_limit_readscale",
        allowedtypes=AC | HYBRID,
        native_min_value=0.1,
        native_max_value=10.0,
        native_step=0.1,
        entity_category=EntityCategory.DIAGNOSTIC,
        initvalue=1,
        entity_registry_enabled_default=False,
        write_method=WRITE_DATA_LOCAL,
    ),
    SolaxModbusNumberEntityDescription(
        name="Config Max Export",
        key="config_max_export",
        allowedtypes=AC | HYBRID,
        native_min_value=600,
        native_max_value=60000,
        entity_category=EntityCategory.DIAGNOSTIC,
        initvalue=15000,
        native_step=200,
        entity_registry_enabled_default=False,
        write_method=WRITE_DATA_LOCAL,
    ),
    SolaxModbusNumberEntityDescription(
        name="Config Measured Power Offset",
        key="measured_power_offset",
        allowedtypes=AC | HYBRID | MIC,
        native_min_value=-200,
        native_max_value=200,
        native_step=0.5,
        native_unit_of_measurement=UnitOfPower.WATT,
        entity_category=EntityCategory.CONFIG,
        initvalue=0,
        entity_registry_enabled_default=False,
        write_method=WRITE_DATA_LOCAL,
    ),
    SolaxModbusNumberEntityDescription(
        name="Config Measured Power Gain",
        key="measured_power_gain",
        allowedtypes=AC | HYBRID | MIC,
        native_min_value=90,  # Allow correction up to +/-10%.
        native_max_value=110,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        initvalue=100,
        entity_registry_enabled_default=False,
        write_method=WRITE_DATA_LOCAL,
    ),
    ###
    #
    #  Normal number types
    #
    ###
    SolaxModbusNumberEntityDescription(
        name="Backup Min SoC",
        key="backup_discharge_min_soc",
        register=0x67,
        fmt="i",
        native_min_value=15,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Backup Charge Battery to",
        key="backup_nightcharge_upper_soc",
        register=0x66,
        fmt="i",
        native_min_value=30,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Minimum Capacity",
        key="battery_minimum_capacity",
        register=0x20,
        fmt="i",
        native_min_value=10,
        native_max_value=99,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        state="battery_minimum_capacity",
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        icon="mdi:battery-sync",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Minimum Capacity - Grid-tied",
        key="battery_minimum_capacity_gridtied",
        register=0xA7,
        fmt="i",
        native_min_value=10,
        native_max_value=99,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        state="battery_minimum_capacity_gridtied",
        allowedtypes=HYBRID | GEN3,
        icon="mdi:battery-sync",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Charge Max Current",  # multiple versions depending on GEN
        key="battery_charge_max_current",
        register=0x24,
        fmt="f",
        native_min_value=0,
        native_max_value=20,  # default (new default, was 50)
        native_step=0.1,
        scale=0.1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Charge Max Current",  # multiple versions depending on GEN
        key="battery_charge_max_current",
        register=0x24,
        fmt="f",
        native_min_value=0,
        native_max_value=20,  # default (new default, was 50)
        native_step=0.1,
        scale=0.01,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=HYBRID | GEN2,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Discharge Max Current",
        key="battery_discharge_max_current",
        register=0x25,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=20,  # universal default
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Discharge Max Current",
        key="battery_discharge_max_current",
        register=0x25,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=20,  # universal default
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=HYBRID | GEN2,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Threshold Off Consumption",
        key="consume_off_power",
        register=0xB9,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",)},
        fmt="i",
        native_min_value=0,
        native_max_value=8000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Control User Limit",
        key="export_control_user_limit",
        register=0x42,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=2500,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN | GEN2 | GEN3,
        max_exceptions=MAX_EXPORT,
        icon="mdi:home-export-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Control User Limit",
        key="export_control_user_limit",
        register=0x42,
        fmt="i",
        native_min_value=0,
        native_max_value=6000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X1,
        max_exceptions=MAX_EXPORT,
        icon="mdi:home-export-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Control User Limit",
        key="export_control_user_limit",
        register=0x42,
        fmt="i",
        native_min_value=0,
        native_max_value=6000,
        scale=10,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
        max_exceptions=MAX_EXPORT,
        icon="mdi:home-export-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Min SoC",
        key="eps_min_soc",
        device_group="eps",
        register=0x44,
        fmt="i",
        native_min_value=10,
        native_max_value=25,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        min_exceptions=MIN_SOC,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | EPS,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Restart SoC",
        key="eps_restart_soc",
        device_group="eps",
        register=0x8E,
        fmt="i",
        native_min_value=15,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | EPS,
        icon="mdi:battery-charging-medium",
    ),
    SolaxModbusNumberEntityDescription(
        name="Max Charge",
        key="generator_max_charge",
        register=0xC8,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        fmt="f",
        native_min_value=0,
        native_max_value=300,
        native_step=0.1,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X1,
    ),
    SolaxModbusNumberEntityDescription(
        name="Max Charge",
        key="generator_max_charge",
        register=0xC8,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        fmt="f",
        native_min_value=0,
        native_max_value=300,
        native_step=0.1,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Feed-In Priority Min SoC",
        key="feedin_discharge_min_soc",
        register=0x65,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        min_exceptions=MIN_SOC,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Feed-In Priority Charge Battery to",
        key="feedin_nightcharge_upper_soc",
        register=0x64,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Main Breaker Current Limit",
        key="main_breaker_current_limit",
        register=0x71,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X1,
    ),
    SolaxModbusNumberEntityDescription(
        name="Main Breaker Current Limit",
        key="main_breaker_current_limit",
        register=0x71,
        fmt="i",
        native_min_value=10,
        native_max_value=250,
        native_step=1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Bias Power",
        key="bias_power",
        register=0x119,
        sensor_key="bias_power",
        fmt="i",
        native_min_value=1,
        native_max_value=500,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:tune-variant",
    ),
    SolaxModbusNumberEntityDescription(
        name="Threshold On Feed-in Power",
        key="feedin_on_power",
        register=0xB7,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",)},
        fmt="i",
        native_min_value=0,
        native_max_value=8000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Force Time P1 Max Capacity",
        key="forcetime_period_1_max_capacity",
        register=0xA4,
        fmt="i",
        native_min_value=5,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:battery-sync",
    ),
    SolaxModbusNumberEntityDescription(
        name="Force Time P2 Max Capacity",
        key="forcetime_period_2_max_capacity",
        register=0xA5,
        fmt="i",
        native_min_value=5,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:battery-sync",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Export Limit",
        key="grid_export_limit",
        register=0x52,
        fmt="i",
        native_min_value=-6000,
        native_max_value=6000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:home-export-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Export Limit",
        key="grid_export_limit",
        register=0x51,
        fmt="i",
        native_min_value=-5000,
        native_max_value=5000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN2,
        icon="mdi:home-export-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Maximum Per Day",
        key="maximum_per_day_on",
        register=0xBC,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",)},
        fmt="i",
        native_min_value=5,
        native_max_value=1200,
        native_step=5,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Minimum Per On Signal",
        key="minimum_per_on_signal",
        register=0xBB,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",)},
        fmt="i",
        native_min_value=5,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Selfuse Backup SoC",
        key="selfuse_backup_soc",
        register=0xC5,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:battery-sync",
    ),
    SolaxModbusNumberEntityDescription(
        name="Self Use Min SoC",
        key="selfuse_discharge_min_soc",
        register=0x61,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        min_exceptions=MIN_SOC,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Self Use Charge Battery to",
        key="selfuse_nightcharge_upper_soc",
        register=0x63,
        active_when={"selfuse_night_charge_enable": (1,)},
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Threshold Off Battery SoC",
        key="switch_off_soc",
        register=0xBA,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",)},
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Switch On SoC",
        key="switch_on_soc",
        register=0xB8,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Charge Upper SoC",
        key="battery_charge_upper_soc",
        register=0xE0,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Switch On SoC",
        key="generator_switch_on_soc",
        register=0xE4,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",), "generator_start_method": ("Reference SOC",)},
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="Switch Off SoC",
        key="generator_switch_off_soc",
        register=0xE5,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",), "generator_start_method": ("Reference SOC",)},
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="Max Run Time",
        key="generator_max_run_time",
        register=0xE6,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",)},
        fmt="i",
        native_min_value=1,
        native_max_value=1440,
        native_step=5,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="Max Rest Time",
        key="generator_min_rest_time",
        register=0xE7,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",)},
        fmt="i",
        native_min_value=1,
        native_max_value=1440,
        native_step=5,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P1 Limit",
        key="peakshaving_discharge_limit_1",
        register=0xEE,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN4 | GEN5,
        modbus_max=99,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P1 Limit",
        key="peakshaving_discharge_limit_1",
        register=0xEE,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN4 | GEN5 | X1,
        modbus_min=100,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P1 Limit",
        key="peakshaving_discharge_limit_1",
        register=0xEE,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        scale=0.1,
        allowedtypes=HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P2 Limit",
        key="peakshaving_discharge_limit_2",
        register=0xEF,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN4 | GEN5,
        modbus_max=99,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P2 Limit",
        key="peakshaving_discharge_limit_2",
        register=0xEF,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN4 | GEN5 | X1,
        modbus_min=100,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P2 Limit",
        key="peakshaving_discharge_limit_2",
        register=0xEF,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        scale=0.1,
        allowedtypes=HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Discharge P2 Limit",
        key="peakshaving_discharge_limit_2",
        register=0xEF,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Charge Limit",
        key="peakshaving_charge_limit",
        register=0xF1,
        fmt="i",
        native_min_value=0,
        native_max_value=7500,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6 | X1,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Charge Limit",
        key="peakshaving_charge_limit",
        register=0xF1,
        fmt="i",
        native_min_value=0,
        native_max_value=15000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6 | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Max SoC",
        key="peakshaving_max_soc",
        register=0xF2,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Peak Shaving Reserved SoC",
        key="peakshaving_reserved_soc",
        register=0xF3,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="EV Charger Address",
        key="ev_charger_address",
        register=0xF9,
        sensor_key="ev_charger_address",
        fmt="i",
        native_min_value=0,
        native_max_value=255,
        native_step=1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:ev-station",
    ),
    SolaxModbusNumberEntityDescription(
        name="Adapt Box G2 Address",
        key="adapt_box_g2_address",
        register=0xFB,
        sensor_key="adapt_box_g2_address",
        fmt="i",
        native_min_value=0,
        native_max_value=255,
        native_step=1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:connection",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge Battery To",
        key="generator_charge_soc",
        register=0x10A,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_charge": (1,)},
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge Battery To",
        key="generator_charge_soc",
        register=0x10D,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_charge": (1,)},
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaxModbusNumberEntityDescription(
        name="Hold Min Power",
        key="generator_min_power",
        fmt="i",
        register=0x10E,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",)},
        native_min_value=0,
        native_max_value=60000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    #####
    #
    # (Modbus) Power control direct
    # https://kb.solaxpower.com/solution/detail/2c9fa4148ecd09eb018edf67a87b01d2
    # registers A0-A7 only tested on Gen4 with Firmware: DSP v1.50 ARM v1.47
    #
    #####
    SolaxModbusNumberEntityDescription(
        name="Remote Control Active Power (mode 1; direct)",
        key="remotecontrol_active_power_direct",
        register_data_type=REGISTER_S32,
        fmt="i",
        register=0x7E,
        native_min_value=-30000,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        # min_exceptions_minus=MAX_EXPORT,  # negative
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Reactive Power (mode 1; direct)",
        key="remotecontrol_reactive_power_direct",
        register_data_type=REGISTER_S32,
        fmt="i",
        register=0x80,
        native_min_value=-4000,
        native_max_value=4000,
        native_step=100,
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=NumberDeviceClass.REACTIVE_POWER,
        initvalue=0,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Duration (mode 1; direct)",
        key="remotecontrol_duration_direct",
        register_data_type=REGISTER_U16,
        fmt="i",
        register=0x82,
        icon="mdi:home-clock",
        initvalue=60,  # seconds
        native_min_value=0,
        native_max_value=28800,
        native_step=60,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Target SoC (mode 3; direct)",
        key="remotecontrol_target_soc_direct",
        register=0x83,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Target Energy (mode 2; direct)",
        key="remotecontrol_target_energy_direct",
        register_data_type=REGISTER_U32,
        fmt="i",
        register=0x84,
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=NumberDeviceClass.ENERGY,
        initvalue=0,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Charge/Discharge Power (mode 2/3; direct)",
        key="remotecontrol_charge_discharge_power_direct",
        register_data_type=REGISTER_S32,
        fmt="i",
        register=0x86,
        native_min_value=-30000,
        native_max_value=30000,
        max_exceptions=MAX_EXPORT,  # rated power, e.g. X3-Aelio 60 kW, instead of a fixed 30 kW
        min_exceptions_minus=MAX_EXPORT,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Timeout (mode 1-7; direct)",
        key="remotecontrol_timeout_direct",
        register_data_type=REGISTER_U16,
        fmt="i",
        register=0x88,
        icon="mdi:home-clock",
        initvalue=0,  # seconds -
        native_min_value=0,
        native_max_value=28800,
        native_step=60,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Push Mode Power (mode 4; direct)",
        key="remotecontrol_push_mode_power_direct",
        register_data_type=REGISTER_S32,
        fmt="i",
        register=0x89,
        native_min_value=-30000,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control PV Power Limit (mode 8/9, direct)",
        key="remotecontrol_pv_power_limit_direct",
        register_data_type=REGISTER_U32,
        fmt="i",
        register=0xA2,
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=15000,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=HYBRID | GEN4,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Push Mode Power (mode 8/9; direct)",
        key="remotecontrol_push_mode_power_8_9_direct",
        register_data_type=REGISTER_S32,
        fmt="i",
        register=0xA4,
        native_min_value=-30000,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        initvalue=0,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=HYBRID | GEN4,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Duration (mode 8; direct)",
        key="remotecontrol_duration_8_direct",
        register_data_type=REGISTER_U16,
        fmt="i",
        register=0xA6,
        icon="mdi:home-clock",
        initvalue=00,  # seconds
        native_min_value=0,
        native_max_value=28800,
        native_step=60,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=HYBRID | GEN4,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Target SoC (mode 9; direct)",
        key="remotecontrol_target_soc_9_direct",
        register=0xA6,
        register_data_type=REGISTER_U16,
        fmt="i",
        initvalue=100,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=HYBRID | GEN4,
        suggested_display_precision=0,
    ),
    SolaxModbusNumberEntityDescription(
        name="Remote Control Timeout (mode 8/9; direct)",
        key="remotecontrol_timeout_8_9_direct",
        register_data_type=REGISTER_U16,
        fmt="i",
        register=0xA7,
        icon="mdi:home-clock",
        initvalue=0,  # seconds -
        native_min_value=0,
        native_max_value=28800,
        native_step=60,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        allowedtypes=HYBRID | GEN4,
        suggested_display_precision=0,
    ),
    #####
    #
    # Boost
    #
    #####
    SolaxModbusNumberEntityDescription(
        name="Export Power Limit",
        key="export_power_limit",
        register=0x604,
        fmt="i",
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN2 | X1,
    ),
    #####
    #
    # MIC
    #
    #####
    SolaxModbusNumberEntityDescription(
        name="PV Limit",
        key="pv_limit",
        register=0x603,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=MIC | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Power Limit",
        key="export_power_limit",
        register=0x604,
        fmt="i",
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN4,
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Power Limit",
        key="export_power_limit",
        register=0x61D,
        fmt="i",
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Active Power Limit",
        key="active_power_limit",
        register=0x638,
        fmt="i",
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN2 | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Power Limit",
        key="export_power_limit",
        device_group="settings",
        register=0x65C,
        register_data_type=REGISTER_U16,
        active_when={"export_control_mode": ("Meter",)},
        fmt="i",
        native_min_value=0,
        native_max_value=60000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN2 | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Power Limits",
        key="pv_limit",
        register=0x60F,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=MIC | GEN | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Power Limits",
        key="pv_limit",
        register=0x60F,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=MIC | GEN3,
    ),
    SolaxModbusNumberEntityDescription(
        name="PV Limit",
        key="pv_limit",
        register=0x669,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=MIC | GEN2 | X3,
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Upper 1",
        key="grid_voltage_upper_1",
        device_group="settings",
        register=0x60B,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Upper 2",
        key="grid_voltage_upper_2",
        device_group="settings",
        register=0x604,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Upper 3",
        key="grid_voltage_upper_3",
        device_group="settings",
        register=0x670,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Lower 1",
        key="grid_voltage_lower_1",
        device_group="settings",
        register=0x60A,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Lower 2",
        key="grid_voltage_lower_2",
        device_group="settings",
        register=0x603,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Lower 3",
        key="grid_voltage_lower_3",
        device_group="settings",
        register=0x671,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage 10 min Average",
        key="grid_voltage_10min_average",
        device_group="settings",
        register=0x609,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Upper 1 Time",
        key="grid_voltage_upper_1_time",
        device_group="settings",
        register=0x643,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Upper 2 Time",
        key="grid_voltage_upper_2_time",
        device_group="settings",
        register=0x646,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Lower 1 Time",
        key="grid_voltage_lower_1_time",
        device_group="settings",
        register=0x642,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Voltage Lower 2 Time",
        key="grid_voltage_lower_2_time",
        device_group="settings",
        register=0x647,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Upper 1",
        key="grid_frequency_upper_1",
        device_group="settings",
        register=0x60D,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Upper 2",
        key="grid_frequency_upper_2",
        device_group="settings",
        register=0x606,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Lower 1",
        key="grid_frequency_lower_1",
        device_group="settings",
        register=0x60C,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Lower 2",
        key="grid_frequency_lower_2",
        device_group="settings",
        register=0x605,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Upper 1 Time",
        key="grid_frequency_upper_1_time",
        device_group="settings",
        register=0x645,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Upper 2 Time",
        key="grid_frequency_upper_2_time",
        device_group="settings",
        register=0x648,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Lower 1 Time",
        key="grid_frequency_lower_1_time",
        device_group="settings",
        register=0x644,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Grid Frequency Lower 2 Time",
        key="grid_frequency_lower_2_time",
        device_group="settings",
        register=0x649,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Connection Time",
        key="connection_time",
        device_group="settings",
        register=0x602,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=1000,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Reconnection Time",
        key="reconnection_time",
        device_group="settings",
        register=0x63F,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=1000,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Soft Start Slope",
        key="soft_start_slope",
        device_group="settings",
        register=0x652,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Reconnection Gradient",
        key="reconnection_gradient",
        device_group="settings",
        register=0x653,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Over Frequency Point",
        key="over_frequency_point",
        device_group="settings",
        register=0x621,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Over Frequency Ramp",
        key="over_frequency_ramp",
        device_group="settings",
        register=0x622,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Over Frequency Recover Point",
        key="over_frequency_recover_point",
        device_group="settings",
        register=0x64A,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Over Frequency Droop Rate",
        key="over_frequency_droop_rate",
        device_group="settings",
        register=0x64B,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Over Frequency Exit Delay",
        key="over_frequency_exit_delay",
        device_group="settings",
        register=0x64C,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Over Frequency Max Point",
        key="over_frequency_max_point",
        device_group="settings",
        register=0x64D,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Under Frequency Point",
        key="under_frequency_point",
        device_group="settings",
        register=0x624,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Under Frequency Ramp",
        key="under_frequency_ramp",
        device_group="settings",
        register=0x625,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Under Frequency Recover Point",
        key="under_frequency_recover_point",
        device_group="settings",
        register=0x64E,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="Under Frequency Droop Rate",
        key="under_frequency_droop_rate",
        device_group="settings",
        register=0x64F,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Under Frequency Exit Delay",
        key="under_frequency_exit_delay",
        device_group="settings",
        register=0x650,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=655,
        native_step=0.01,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Under Frequency Min Point",
        key="under_frequency_min_point",
        device_group="settings",
        register=0x651,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=45,
        native_max_value=65,
        native_step=0.01,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=NumberDeviceClass.FREQUENCY,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Voltage 1",
        key="pu_voltage_1",
        device_group="settings",
        register=0x634,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Voltage 2",
        key="pu_voltage_2",
        device_group="settings",
        register=0x635,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Voltage 3",
        key="pu_voltage_3",
        device_group="settings",
        register=0x636,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Voltage 4",
        key="pu_voltage_4",
        device_group="settings",
        register=0x637,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=100,
        native_max_value=350,
        native_step=0.1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=NumberDeviceClass.VOLTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Power 1",
        key="pu_power_1",
        device_group="settings",
        register=0x656,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Power 2",
        key="pu_power_2",
        device_group="settings",
        register=0x657,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Power 3",
        key="pu_power_3",
        device_group="settings",
        register=0x658,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) Power 4",
        key="pu_power_4",
        device_group="settings",
        register=0x659,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="P(U) 3Tau",
        key="pu_3tau",
        device_group="settings",
        register=0x655,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=1000,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:timer-outline",
    ),
    SolaxModbusNumberEntityDescription(
        name="Power Factor",
        key="power_factor_setting",
        device_group="settings",
        register=0x627,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=1,
        native_step=0.01,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:angle-acute",
    ),
    SolaxModbusNumberEntityDescription(
        name="Fix Q Power",
        key="fix_q_power",
        device_group="settings",
        register=0x61F,
        register_data_type=REGISTER_S16,
        fmt="i",
        native_min_value=-60000,
        native_max_value=60000,
        native_step=1,
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=NumberDeviceClass.REACTIVE_POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:flash",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Pf1 Limit Up",
        key="cos_phi_pf1_limit_up",
        device_group="settings",
        register=0x628,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=1,
        native_step=0.01,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:angle-acute",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Pf2 Limit Down",
        key="cos_phi_pf2_limit_down",
        device_group="settings",
        register=0x629,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=1,
        native_step=0.01,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:angle-acute",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Pf3 Limit Up",
        key="cos_phi_pf3_limit_up",
        device_group="settings",
        register=0x62A,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=1,
        native_step=0.01,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:angle-acute",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Pf4 Limit Down",
        key="cos_phi_pf4_limit_down",
        device_group="settings",
        register=0x62B,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.01,
        native_min_value=0,
        native_max_value=1,
        native_step=0.01,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:angle-acute",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Power Ratio 1",
        key="cos_phi_power_ratio_1",
        device_group="settings",
        register=0x62C,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Power Ratio 2",
        key="cos_phi_power_ratio_2",
        device_group="settings",
        register=0x62D,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Power Ratio 3",
        key="cos_phi_power_ratio_3",
        device_group="settings",
        register=0x62E,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Cos Phi Power Ratio 4",
        key="cos_phi_power_ratio_4",
        device_group="settings",
        register=0x62F,
        register_data_type=REGISTER_U16,
        fmt="f",
        scale=0.1,
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaxModbusNumberEntityDescription(
        name="Export Power Limit Hard",
        key="export_power_limit_hard",
        device_group="settings",
        register=0x65D,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=60000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusNumberEntityDescription(
        name="Bias Power Total",
        key="pgrid_bias_power_total",
        device_group="settings",
        register=0x66D,
        register_data_type=REGISTER_U16,
        active_when={"pgrid_control_mode": ("Total",)},
        fmt="i",
        native_min_value=1,
        native_max_value=1500,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusNumberEntityDescription(
        name="Bias Power Per Phase",
        key="pgrid_bias_power_per_phase",
        device_group="settings",
        register=0x66F,
        register_data_type=REGISTER_U16,
        active_when={"pgrid_control_mode": ("Per Phase",)},
        fmt="i",
        native_min_value=1,
        native_max_value=1500,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusNumberEntityDescription(
        name="General Control Value",
        key="general_control_value",
        device_group="settings",
        register=0x65E,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=60000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusNumberEntityDescription(
        name="General Control Value Hard",
        key="general_control_value_hard",
        device_group="settings",
        register=0x65F,
        register_data_type=REGISTER_U16,
        fmt="i",
        native_min_value=0,
        native_max_value=60000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusNumberEntityDescription(
        name="Active Power Limit",
        key="active_power_limit",
        register=0x669,  #  Alternate RAM based register to EEPROM based 0x612
        fmt="i",
        native_min_value=0,
        native_max_value=30000,
        native_step=100,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=MIC | GEN4,
    ),
]

# ================================= Switch Declarations ============================================================

SWITCH_TYPES: Sequence["SolaXModbusSwitchEntityDescription"] = [
    SolaXModbusSwitchEntityDescription(
        name="Lease Mode",
        key="lease_mode",
        device_group="settings",
        register=0x661,
        sensor_key="lease_mode",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:file-document-edit",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Parallel Enable",
        key="parallel_enable_mic",
        device_group="pm",
        register=0x665,
        sensor_key="parallel_enable_mic",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3 | PM,
        icon="mdi:server-network",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Q(u) Lock Enable",
        key="qu_lock_enable",
        device_group="settings",
        register=0x654,
        sensor_key="qu_lock_enable",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:lock",
    ),
    SolaXModbusSwitchEntityDescription(
        name="External Signal",
        key="external_signal",
        device_group="settings",
        register=0x662,
        sensor_key="external_signal",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:import",
    ),
    SolaXModbusSwitchEntityDescription(
        name="External Failed",
        key="external_failed",
        device_group="settings",
        register=0x663,
        sensor_key="external_failed",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:alert-circle",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Backup Grid Charge",
        key="backup_gridcharge",
        register=0x94,
        sensor_key="backup_gridcharge",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:transmission-tower",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Charge/Discharge P2",
        key="charge_and_discharge_period2_enable",
        register=0x6C,
        sensor_key="charge_and_discharge_period2_enable",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-clock",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Cloud Control",
        key="cloud_control",
        register=0x99,
        sensor_key="cloud_control",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:cloud",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Discharge Cut Off Point Different",
        key="discharge_cut_off_point_different",
        register=0xA6,
        sensor_key="discharge_cut_off_point_different",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Device Lock",
        key="device_lock",
        register=0xB5,
        sensor_key="device_lock",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:lock",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Hot Standby",
        key="hotstandby",
        register=0x99,
        sensor_key="hotstandby",
        value_function=value_function_disable_enable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Extend BMS Setting",
        key="extend_bms_setting",
        register=0x9A,
        sensor_key="extend_bms_setting",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Battery Heating",
        key="battery_heating",
        register=0xCF,
        sensor_key="battery_heating",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:heating-coil",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Battery to EV Charger",
        key="battery_to_ev_charger",
        register=0xE1,
        sensor_key="battery_to_ev_charger",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="MPPT",
        key="mppt",
        register=0x48,
        sensor_key="mppt",
        value_function=value_function_enable_disable,
        allowedtypes=HYBRID | GEN4 | GEN5,
        modbus_max=99,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Peak Shaving Charge from Grid",
        key="peakshaving_charge_from_grid",
        register=0xF0,
        sensor_key="peakshaving_charge_from_grid",
        value_function=value_function_enable_disable,
        allowedtypes=HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="VPP Exit Idle",
        key="vpp_exit_idle_enable",
        register=0xF4,
        sensor_key="vpp_exit_idle_enable",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:power-plug",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Fast CT Check",
        key="fast_ct_check_enable",
        register=0xF5,
        sensor_key="fast_ct_check_enable",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:current-ac",
    ),
    SolaXModbusSwitchEntityDescription(
        name="CT Cycle Detection",
        key="ct_cycle_detection",
        register=0xFD,
        sensor_key="ct_cycle_detection",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Mute",
        key="eps_mute",
        device_group="eps",
        register=0x43,
        sensor_key="eps_mute",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | EPS,
        icon="mdi:volume-mute",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Mode without Battery",
        key="eps_mode_without_battery",
        device_group="eps",
        register=0xFE,
        sensor_key="eps_mode_without_battery",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | EPS,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Schedule P2",
        key="generator_time_2",
        register=0x104,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        sensor_key="generator_time_2",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Charge Battery from Generator",
        key="generator_charge",
        register=0x109,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        sensor_key="generator_charge",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Schedule P2",
        key="generator_time_2",
        register=0x107,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        sensor_key="generator_time_2",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Charge Battery from Generator",
        key="generator_charge",
        register=0x10C,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        sensor_key="generator_charge",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Lease Mode",
        key="lease_mode",
        register=0xB4,
        sensor_key="lease_mode",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Manual Mode Control",
        key="manual_mode_control",
        register=0xB6,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Manual Mode",)},
        sensor_key="manual_mode_control",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Phase Power Balance X3",
        key="phase_power_balance_x3",
        register=0x9E,
        sensor_key="phase_power_balance_x3",
        value_function=value_function_enable_disable,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | X3,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Schedule",
        key="schedule",
        register=0xBD,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",)},
        sensor_key="schedule",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Selfuse Mode Backup",
        key="selfuse_mode_backup",
        register=0xC4,
        sensor_key="selfuse_mode_backup",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSwitchEntityDescription(
        name="Self Use Charge from Grid",
        key="selfuse_night_charge_enable",
        register=0x62,
        sensor_key="selfuse_night_charge_enable",
        value_function=value_function_enable_disable,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    #####
    #
    # MIC
    #
    #####
    SolaXModbusSwitchEntityDescription(
        name="MPPT",
        key="mppt",
        register=0x602,
        sensor_key="mppt",
        value_function=value_function_enable_disable,
        allowedtypes=MIC | GEN4,
        icon="mdi:dip-switch",
    ),
]

# ================================= Select Declarations ============================================================

SELECT_TYPES: Sequence["SolaxModbusSelectEntityDescription"] = [
    ###
    #
    #  Data only select types
    #
    ###
    SolaxModbusSelectEntityDescription(
        name="Remote Control Power Control (mode 1)",
        key="remotecontrol_power_control",
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        option_dict={
            0: "Disabled",
            1: "Enabled Power Control",  # battery charge level in absence of PV
            11: "Enabled Grid Control",  # computed variation of Power Control, grid import level in absence of PV
            12: "Enabled Battery Control",  # computed variation of Power Control, battery import without of PV
            110: "Enabled Self Use",  # variation of Grid Control with fixed target 0
            120: "Enabled Feedin Priority",  # variation of Battery Control with fixed target 0
            130: "Enabled No Discharge",  # missing HL from grid
            # 2: "Enabled Quantity Control",
            # 3: "Enabled SOC Target Control",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        initvalue=0,  # Disabled
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Remote Control Set Type (mode 1-9)",
        key="remotecontrol_set_type",
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        option_dict={
            1: "Set",
            2: "Update",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        initvalue=1,  # Set
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Remote Control Power Control Mode (mode 8/9)",
        key="remotecontrol_power_control_mode",
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
        option_dict={
            0: "Disabled",  # not in older documentation, in recent docs added
            8: "Mode 8 - PV and BAT control - Duration",
            81: "Negative Injection Price",
            82: "Negative Injection and Consumption Price",
            83: "Export-First Battery Limit",
            84: "Enabled Grid Control",
            85: "Enabled No Discharge",
            86: "Enabled Feedin Priority",
            # 9:  "Mode 9 - PV and BAT control - Target SOC",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        initvalue=0,  # Disabled
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Remote Control Timeout Next Motion (mode 1-9)",
        key="remotecontrol_timeout_next_motion",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        option_dict={
            0xA0: "VPP Off",
            0xA1: "default choice",
        },
        initvalue=0xA1,
        register_data_type=REGISTER_U16,
        write_method=WRITE_DATA_LOCAL,
    ),
    SolaxModbusSelectEntityDescription(
        name="External House Load Source",
        key="external_house_load_source",
        write_method=WRITE_DATA_LOCAL,
        initvalue=None,  # empty = no source, derived value used
        dynamic_options=True,
        dynamic_device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-lightning-bolt-outline",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        # option_dict stays None: options come from the entity registry at runtime
    ),
    SolaxModbusSelectEntityDescription(
        name="External Measured Power Source",
        key="external_measured_power_source",
        write_method=WRITE_DATA_LOCAL,
        initvalue=None,
        dynamic_options=True,
        dynamic_device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-lightning-bolt-outline",
        allowedtypes=AC | HYBRID | MIC,
    ),
    SolaxModbusSelectEntityDescription(
        name="External Generator Power Source",
        key="external_generator_power_source",
        write_method=WRITE_DATA_LOCAL,
        initvalue=None,
        dynamic_options=True,
        dynamic_device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-lightning-bolt-outline",
        allowedtypes=AC | HYBRID | MIC,
    ),
    ###
    #
    #  Normal select types
    #
    ###
    SolaxModbusSelectEntityDescription(
        name="Lock State",
        key="lock_state",
        register=0x0,
        option_dict={
            0: "Locked",
            2014: "Unlocked",
            6868: "Unlocked - Advanced",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:lock-question",
    ),
    SolaxModbusSelectEntityDescription(
        name="Allow Grid Charge",
        key="allow_grid_charge",
        register=0x40,
        option_dict={
            0: "Both Forbidden",
            1: "Period 1 Allowed",
            2: "Period 2 Allowed",
            3: "Both Allowed",
        },
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Meter 1 Direction",
        key="meter_1_direction",
        register=0x00A4,
        option_dict={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="Meter 2 Direction",
        key="meter_2_direction",
        register=0x00A5,
        option_dict={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charger Use Mode",
        key="charger_use_mode",
        register=0x1F,
        option_dict={
            0: "Self Use Mode",
            1: "Force Time Use",
            2: "Back Up Mode",
        },
        allowedtypes=HYBRID | GEN2,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charger Use Mode",
        key="charger_use_mode",
        register=0x1F,
        option_dict={
            0: "Self Use Mode",
            1: "Force Time Use",
            2: "Back Up Mode",
            3: "Feedin Priority",
        },
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charger Use Mode",
        key="charger_use_mode",
        register=0x1F,
        option_dict={
            0: "Self Use Mode",
            1: "Feedin Priority",
            2: "Back Up Mode",
            3: "Manual Mode",
            4: "PeakShaving",
            5: "Smart Schedule",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Meter 1 Direction",
        key="meter_1_direction",
        register=0xAB,
        option_dict={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN3,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="Meter 2 Direction",
        key="meter_2_direction",
        register=0xAC,
        option_dict={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN3,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="Export Duration",
        key="export_duration",
        register=0x9F,
        option_dict={
            4: "Default",
            900: "15 Minutes",
            1800: "30 Minutes",
            2700: "45 Minutes",
            3600: "60 Minutes",
            5400: "90 Minutes",
            7200: "120 Minutes",
        },
        allowedtypes=AC | HYBRID | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-export-outline",
    ),
    SolaxModbusSelectEntityDescription(
        name="Dry Contact Mode",
        key="dry_contact_mode",
        register=0xC3,
        device_group="dry_contact",
        option_dict={
            0: "Load Management",
            1: "Generator Control",
        },
        allowedtypes=AC | HYBRID | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="External Generator",
        key="generator_control",
        register=0xC7,
        device_group="external_generator",
        option_dict={
            0: "Disabled",
            1: "ATS Control",
            2: "Dry Contact",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Start Gen Method",
        key="generator_start_method",
        register=0xE3,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",)},
        option_dict={
            0: "Reference SOC",
            1: "Immediately",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Shadow Fix Function Level PV3 (GMPPT)",
        key="shadow_fix3_enable",
        register=0xFC,
        option_dict={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=HYBRID | GEN5 | MPPT3,
        icon="mdi:dip-switch",
    ),
    #####
    #
    # Gen4 Generator Block
    #
    #####
    #####
    #
    # Gen5 Generator Block
    #
    #####
    SolaxModbusSelectEntityDescription(
        name="Manual Mode Select",
        key="manual_mode_select",
        register=0x20,
        option_dict={
            0: "Stop Charge and Discharge",
            1: "Force Charge",
            2: "Force Discharge",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Parallel Setting",
        key="parallel_setting",
        register=0xC6,
        option_dict={
            0: "Free",
            1: "Master",
            2: "Slave",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Grid Bias Direction",
        key="pgrid_bias",
        register=0x8D,
        option_dict={
            0: "Disabled",
            1: "Grid",
            2: "Inverter",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Shadow Fix Function Level PV2 (GMPPT)",
        key="shadow_fix_function_level_pv2_gmppt",
        register=0x98,
        option_dict={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Shadow Fix Function Level PV1 (GMPPT)",
        key="shadow_fix_function_level_pv1_gmppt",
        register=0x9C,
        option_dict={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Load Management",
        key="work_mode",
        register=0xC2,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",)},
        option_dict={
            0: "Disabled",
            1: "Manual Mode",
            2: "Smart Save",
        },
        allowedtypes=AC | HYBRID | GEN4,
        icon="mdi:dip-switch",
    ),
    #####
    #
    # (Modbus) Power control direct
    # https://kb.solaxpower.com/solution/detail/2c9fa4148ecd09eb018edf67a87b01d2
    # registers A0-A7 only tested on Gen4 with Firmware: DSP v1.50 ARM v1.47
    #
    #####
    SolaxModbusSelectEntityDescription(
        name="Modbus Power Control (direct)",
        key="modbus_power_control_direct",
        register=0x7C,
        write_method=WRITE_MULTI_MODBUS,
        async_write_function=async_write_direct_vpp,
        option_dict={
            0: "Disabled",
            1: "Enable Power Control Mode",
            2: "Enable Electric Quantity Target Control Mode",
            3: "Enable SOC Target Control Mode",
            4: "Push Power-Positive/Negative Mode",
            5: "Push Power – Zero Mode",
            6: "Self-Consume - Charge/Discharge Mode",
            7: "Self-Consume - Charge Only Mode",
            8: "Individual Setting - Duration Mode",
            9: "Individual Setting - Target SOC Mode",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        initvalue=0,  # Disabled
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Remote Control Target Set Type (mode 1-7; direct)",
        key="remote_control_target_set_type_direct",
        register=0x7D,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        option_dict={
            1: "Set",
            2: "Update",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        initvalue=1,  # Set
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Remote Control Power Control Mode (mode 8/9; direct)",
        key="remote_control_power_control_mode_direct",
        register=0xA0,
        write_method=WRITE_MULTI_MODBUS,
        async_write_function=async_write_direct_vpp,
        option_dict={
            0: "Disabled",
            8: "Individual Setting - Duration Mode",
            9: "Individual Setting - Target SOC Mode",
        },
        allowedtypes=HYBRID | GEN4,
        initvalue=0,  # Disabled
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Power Control Mode Target Set Type (mode 8/9; direct)",
        key="power_control_mode_target_set_type_direct",
        register=0xA1,
        write_method=WRITE_DATA_LOCAL,
        async_write_function=async_write_direct_vpp,
        option_dict={
            1: "Set",
            2: "Update",
        },
        allowedtypes=HYBRID | GEN4,
        initvalue=1,  # Set
        icon="mdi:transmission-tower",
    ),
    #####
    #
    # MIC
    #
    #####
    SolaxModbusSelectEntityDescription(
        name="Lock State",
        key="lock_state",
        register=0x600,
        option_dict={
            0: "Locked",
            2014: "Unlocked",
            6868: "Unlocked - Advanced",
        },
        allowedtypes=MIC | GEN2 | GEN4,
        icon="mdi:lock-question",
    ),
    SolaxModbusSelectEntityDescription(
        name="MPPT Scan Mode PV1",
        key="mppt_scan_mode_pv1",
        register=0x601,
        option_dict={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Q Curve",
        key="q-curve",
        register=0x626,
        register_data_type=REGISTER_U8H,
        option_dict={
            0: "Off",
            1: "Over Excited",
            2: "Under Excited",
            3: "PF(p)",
            4: "Q(u)",
            5: "FixQPower",
        },
        allowedtypes=MIC | GEN3,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Q Curve",
        key="q-curve",
        register=0x62F,
        option_dict={
            0: "Off",
            1: "Over Excited",
            2: "Under Excited",
            3: "PF(p)",
            4: "Q(u)",
            5: "FixQPower",
        },
        allowedtypes=MIC | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Q Curve",
        key="q-curve",
        register=0x640,
        option_dict={
            0: "Off",
            1: "Over Excited",
            2: "Under Excited",
            3: "PF(p)",
            4: "Q(u)",
            5: "FixQPower",
        },
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Export Device",
        key="export_device",
        option_dict={
            0: "Disabled",
            1: "Meter",
            2: "CT",
        },
        register=0x64E,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="Export Device",
        key="export_device",
        option_dict={
            0: "Disabled",
            1: "Meter",
            2: "CT",
        },
        register=0x66C,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="Meter Direction",
        key="meter_1_direction",
        register=0x67F,
        option_dict={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        icon="mdi:meter-electric",
    ),
    SolaxModbusSelectEntityDescription(
        name="MPPT Scan Mode PV2",
        key="mppt_scan_mode_pv2",
        register=0x6A6,
        option_dict={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Safety Code",
        key="safety_code_mic",
        device_group="settings",
        register=0x607,
        option_dict={
            0: "VDE0126",
            1: "ARN4105",
            2: "AS4777 AU",
            3: "G98",
            4: "C10/11",
            5: "E8001",
            6: "EN50438 Netherlands",
            7: "EN50438 Denmark2019 W",
            8: "CEB",
            9: "EN5054",
            10: "NRS097 2 1",
            11: "VDE0126 Greece Island",
            12: "UTE C15 712 Fr",
            13: "IEC61727 In",
            14: "G99",
            15: "VDE0126 Greece",
            16: "France Guyana 50Hz",
            17: "France Island 50Hz",
            18: "France Island 60Hz",
            19: "AS4777 NZ",
            20: "Spain",
            21: "Chile",
            22: "EN50438 Ireland",
            23: "G98 Philippines",
            24: "Czech PPDS",
            25: "EN50438 Czech",
            26: "EN50549 1",
            27: "EN50438 Denmark2019 E",
            28: "RD1699 Island",
            29: "EN50549 Poland",
            30: "MEA Thailand",
            31: "PEA Thailand",
            32: "CEI0 21 ACEA",
            33: "AS4777 B",
            34: "AS4777 C",
            35: "User Defined",
            36: "CQC",
            37: "IEC61727 Br",
            38: "IEC61727",
            39: "IEC61727 Br LV",
            40: "TOR",
            41: "CEI0 16",
            42: "Chile 2021",
            43: "Chile 2021 MT R",
            44: "Chile 2021 MT U",
            45: "Czech 2021 2",
            46: "EN50549 Sweden",
            47: "EN50549 Romania",
            48: "Slovenia",
            49: "SSDG",
            50: "Cyprus2019",
            51: "DEWA",
            52: "EN50549 Estonia",
            53: "Lithuania",
            54: "Mexico",
            55: "Korea",
        },
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:shield-check",
    ),
    SolaxModbusSelectEntityDescription(
        name="PV Connection Mode",
        key="pv_connection_mode",
        device_group="settings",
        register=0x608,
        option_dict={
            0: "Multi",
            1: "Comm",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:solar-panel",
    ),
    SolaxModbusSelectEntityDescription(
        name="Export Control Mode",
        key="export_control_mode",
        device_group="settings",
        register=0x660,
        option_dict={
            0: "Disable",
            1: "Meter",
        },
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower-export",
    ),
    SolaxModbusSelectEntityDescription(
        name="Pgrid Control Mode",
        key="pgrid_control_mode",
        device_group="settings",
        register=0x66B,
        option_dict={
            0: "Total",
            1: "Per Phase",
        },
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Pgrid Bias Total",
        key="pgrid_bias_total",
        device_group="settings",
        register=0x66C,
        active_when={"pgrid_control_mode": ("Total",)},
        option_dict={
            0: "Disable",
            1: "INV",
        },
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Pgrid Bias Per Phase",
        key="pgrid_bias_per_phase",
        device_group="settings",
        register=0x66E,
        active_when={"pgrid_control_mode": ("Per Phase",)},
        option_dict={
            0: "Disable",
            1: "INV",
        },
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:transmission-tower",
    ),
    SolaxModbusSelectEntityDescription(
        name="Master Or Slave",
        key="master_or_slave",
        device_group="pm",
        register=0x667,
        option_dict={
            0: "Slave",
            1: "Master",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3 | PM,
        icon="mdi:server-network",
    ),
    SolaxModbusSelectEntityDescription(
        name="Parallel Number",
        key="parallel_number",
        device_group="pm",
        register=0x666,
        option_dict={
            0: "0",
            1: "1",
            2: "2",
            3: "3",
            4: "4",
            5: "5",
            6: "6",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3 | PM,
        icon="mdi:counter",
    ),
    SolaxModbusSelectEntityDescription(
        name="Language",
        key="inverter_language",
        device_group="settings",
        register=0x632,
        option_dict={
            0: "English",
            1: "German",
            2: "Polish",
            3: "French",
            4: "Portuguese",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:translate",
    ),
    SolaxModbusSelectEntityDescription(
        name="Over Frequency Curve Type",
        key="over_frequency_curve_type",
        device_group="settings",
        register=0x620,
        option_dict={
            1: "Type 1",
            2: "Type 2",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:chart-bell-curve",
    ),
    SolaxModbusSelectEntityDescription(
        name="Under Frequency Curve Type",
        key="under_frequency_curve_type",
        device_group="settings",
        register=0x623,
        option_dict={
            1: "Type 1",
            2: "Type 2",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:chart-bell-curve",
    ),
    SolaxModbusSelectEntityDescription(
        name="MPPT Scan Mode PV3",
        key="mppt_scan_mode_pv3",
        register=0x6A7,
        option_dict={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN4 | MPPT3,
        icon="mdi:dip-switch",
    ),
]

# ================================= Sennsor Declarations ============================================================

SENSOR_TYPES_MAIN: list[SolaXModbusSensorEntityDescription] = [
    # Fault words remain numeric in hub.data; the entity exposes a short summary
    # and raw_value/active_errors attributes without additional reads or timers.
    *[
        SolaXModbusSensorEntityDescription(
            name="Inverter Errors",
            key="inverter_errors",
            register=0x40,
            register_type=REG_INPUT,
            register_data_type=REGISTER_U32,
            order32="little",
            rounding=0,
            fault_bits=fault_bits,
            allowedtypes=HYBRID | generation | phases,
            modbus_min=min_version,
            modbus_max=max_version,
            sleepmode=SLEEPMODE_NONE,
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:alert-circle-outline",
        )
        for generation, phases, min_version, max_version, fault_bits in (
            (GEN2, X1, None, None, GEN2_X1_INVERTER_FAULTS),
            (GEN3, X1, None, None, GEN3_X1_INVERTER_FAULTS),
            (GEN3, X3, None, None, GEN3_X3_INVERTER_FAULTS),
            (GEN4, X1, 1, 99, GEN4_X1_INVERTER_FAULTS),
            (GEN4, X3, 1, 99, GEN4_X3_INVERTER_FAULTS),
            (GEN4, X3, 100, None, GEN4_X3_ESS_INVERTER_FAULTS),
        )
    ],
    *[
        SolaXModbusSensorEntityDescription(
            name="Charger Errors",
            key="charger_errors",
            register=0x42,
            register_type=REG_INPUT,
            register_data_type=REGISTER_U16,
            rounding=0,
            fault_bits=fault_bits,
            allowedtypes=HYBRID | generation | phases,
            modbus_min=min_version,
            modbus_max=max_version,
            sleepmode=SLEEPMODE_NONE,
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:alert-circle-outline",
        )
        for generation, phases, min_version, max_version, fault_bits in ((GEN2, X1, None, None, GEN2_X1_CHARGER_FAULTS),)
    ],
    *[
        SolaXModbusSensorEntityDescription(
            name="Manager Errors",
            key="manager_errors",
            register=0x43,
            register_type=REG_INPUT,
            register_data_type=REGISTER_U16,
            rounding=0,
            fault_bits=fault_bits,
            allowedtypes=HYBRID | generation | phases,
            modbus_min=min_version,
            modbus_max=max_version,
            sleepmode=SLEEPMODE_NONE,
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:alert-circle-outline",
        )
        for generation, phases, min_version, max_version, fault_bits in (
            (GEN2, X1, None, None, GEN2_X1_MANAGER_FAULTS),
            (GEN3, X1 | X3, None, None, GEN3_MANAGER_FAULTS),
            (GEN4, X1 | X3, 1, 99, GEN4_MANAGER_FAULTS),
            (GEN4, X3, 100, None, GEN4_X3_ESS_MANAGER_FAULTS),
        )
    ],
    #####
    #
    # Holding
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Manufacturer",
        key="manufacturer_name",
        register=0x07,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=7,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Model Number",
        key="model_number",
        register=0x0E,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=7,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter ID Number",
        key="inverter_id",
        register=0x15,
        register_data_type=REGISTER_U16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="MateBox Enabled",
        key="matebox_enabled",
        register=0x1E,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN4 | GEN5,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        name="Safety Code",
        key="safety_code",
        register=0x1D,
        scale={
            0: "VDE0126",
            1: "VDE4105",
            2: "AS 4777_2020_A",
            3: "G98/1",
            4: "C10/11",
            5: "TOR",
            6: "EN50438_NL",
            7: "Denmark2019_W",
            8: "CEB",
            9: "CEI021",
            10: "NRS097_2_1",
            11: "VDE0126_Gr_Is",
            12: "UTE_C15_712",
            13: "IEC61727",
            14: "G99/1",
            15: "VDE0126_Gr_Co",
            16: "Guyana",
            17: "C15_712_is_50",
            18: "C15_712_is_60",
            19: "New Zealand",
            20: "RD1699",
            21: "Chile",
            22: "EN50438_Ireland",
            23: "Philippines",
            24: "Czech PPDS_2020",
            25: "Czech_50438",
            26: "EN50549_EU",
            27: "Denmark2019_E",
            28: "RD1699_Island",
            29: "EN50549_Poland",
            30: "MEA_Thailand",
            31: "PEA_Thailand",
            32: "ACEA",
            33: "AS 4777_2020_B",
            34: "AS 4777_2020_C",
            35: "User Define",
            36: "EN50549_Romania",
        },
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN4 | GEN5 | X1,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        name="Safety Code",
        key="safety_code",
        register=0x1D,
        scale={
            0: "VDE0126",
            1: "VDE4105",
            2: "AS 4777_2020_A",
            3: "G98/1",
            4: "C10/11",
            5: "TOR",
            6: "EN50438_NL",
            7: "Denmark2019_W",
            8: "CEB",
            9: "CEI021",
            10: "NRS097_2_1",
            11: "VDE0126_Gr_Is",
            12: "UTE_C15_712",
            13: "IEC61727",
            14: "G99/1",
            15: "VDE0126_Gr_Co",
            16: "Guyana",
            17: "C15_712_is_50",
            18: "C15_712_is_60",
            19: "New Zealand",
            20: "RD1699",
            21: "Chile",
            22: "Israel",
            23: "Czech_PPDS_2020",
            24: "RD1699_Island",
            25: "EN50549_Poland",
            26: "EN50438_Portugal",
            27: "PEA",
            28: "MEA",
            29: "EN50549_Sweden",
            30: "Philippines",
            31: "EN50438_Slovenia",
            32: "Denmark2019_E",
            33: "EN50549_EU",
            34: "AS 4777_2020_B",
            35: "AS 4777_2020_C",
            36: "User-Defined",
            37: "EN50549_Romania",
            38: "CEI016",
            39: "ACEA",
            40: "Chile2021 MT_R",
            41: "Chile2021 MT_U",
            42: "Czech_2022_2",
            43: "G98/NI-1",
            44: "G99/NI-1",
            45: "G99/NI_Type B",
            46: "CQC",
            47: "LA_3P_380",
            48: "LA_3P_220",
        },
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN4 | GEN5 | X3,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        name="Max PV Output Power",
        key="max_pv_output_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0x5A,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp",
        register=0x7B,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm",
        register=0x7C,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp_minor",
        register=0x7D,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter DSP Hardware Version",
        key="firmware_DSP_hardware_version",
        register=0x7E,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp_major",
        register=0x7F,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm_major",
        register=0x80,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Modbus Protocol Version",
        key="modbus_protocol_version",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        register=0x82,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm_minor",
        register=0x83,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Bootloader Version",
        key="bootloader_version",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        register=0x84,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="RTC",
        key="rtc",
        register=0x85,
        register_data_type=REGISTER_WORDS,
        wordcount=6,
        scale=value_function_rtc,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock",
    ),
    SolaXModbusSensorEntityDescription(
        key="charger_use_mode",
        register=0x8B,
        scale={
            0: "Self Use Mode",
            1: "Force Time Use",
            2: "Back Up Mode",
            3: "Feedin Priority",
        },
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charger_use_mode",
        register=0x8B,
        scale={
            0: "Self Use Mode",
            1: "Feedin Priority",
            2: "Back Up Mode",
            3: "Manual Mode",
            4: "PeakShaving",
            5: "Smart Schedule",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_minimum_capacity",
        register=0x8C,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="manual_mode_select",
        register=0x8C,
        scale={
            0: "Stop Charge and Discharge",
            1: "Force Charge",
            2: "Force Discharge",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Type",
        key="battery_type",
        register=0x8D,
        scale={
            0: "Lead Acid",
            1: "Lithium",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:battery-unknown",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Charge Float Voltage",
        key="battery_charge_float_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x8E,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Charge Float Voltage",
        key="battery_charge_float_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x8E,
        scale=0.1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Discharge Cut Off Voltage",
        key="battery_discharge_cut_off_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x8F,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Discharge Cut Off Voltage",
        key="battery_discharge_cut_off_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x8F,
        scale=0.1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_charge_max_current",
        register=0x90,
        scale=0.01,
        rounding=2,
        allowedtypes=HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_charge_max_current",
        register=0x90,
        scale=0.1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_discharge_max_current",
        register=0x91,
        scale=0.01,
        rounding=2,
        allowedtypes=HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_discharge_max_current",
        register=0x91,
        scale=0.1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_start_1",
        register=0x92,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="selfuse_discharge_min_soc",
        register=0x93,
        register_data_type=REGISTER_U8H,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="selfuse_night_charge_enable",
        register=0x93,
        register_data_type=REGISTER_U8L,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_end_1",
        register=0x94,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="selfuse_nightcharge_upper_soc",
        register=0x94,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="feedin_nightcharge_upper_soc",
        register=0x95,
        register_data_type=REGISTER_U8H,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="feedin_discharge_min_soc",
        register=0x95,
        register_data_type=REGISTER_U8L,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_start_1",
        register=0x96,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="backup_nightcharge_upper_soc",
        register=0x96,
        register_data_type=REGISTER_U8H,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="backup_discharge_min_soc",
        register=0x96,
        register_data_type=REGISTER_U8L,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_start_1",
        register=0x97,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_end_1",
        register=0x98,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_end_1",
        register=0x98,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_start_1",
        register=0x99,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_start_2",
        register=0x9A,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_end_1",
        register=0x9A,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_and_discharge_period2_enable",
        register=0x9B,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_end_2",
        register=0x9C,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_start_2",
        register=0x9C,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_end_2",
        register=0x9D,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_start_2",
        register=0x9E,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_start_2",
        register=0x9E,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_end_2",
        register=0x9F,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_end_2",
        register=0xA0,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Restart SoC",
        key="eps_restart_soc",
        native_unit_of_measurement=PERCENTAGE,
        device_group="eps",
        register=0xA0,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6 | EPS,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="hotstandby",
        register=0xA1,
        scale={0: 1, 1: 0},
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="extend_bms_setting",
        register=0xA2,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_heating",
        register=0xA3,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_heating_start_time_1",
        register=0xA4,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_heating_end_time_1",
        register=0xA5,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_heating_start_time_2",
        register=0xA6,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_heating_end_time_2",
        register=0xA7,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Registration Code Pocket",
        key="registration_code_pocket",
        register=0xAA,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=5,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Registration Code Lan",
        key="registration_code_lan",
        register=0xAF,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=5,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        key="pgrid_bias",
        register=0xB2,
        scale={
            0: "Disabled",
            1: "Grid",
            2: "Inverter",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="bias_power",
        register=0x5D,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="fast_ct_check_enable",
        register=0xB3,
        register_type=REG_HOLDING,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="allow_grid_charge",
        register=0xB4,
        scale={
            0: "Both Forbidden",
            1: "Period 1 Allowed",
            2: "Period 2 Allowed",
            3: "Both Allowed",
        },
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="vpp_exit_idle_enable",
        register=0xB4,
        register_type=REG_HOLDING,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Export Control Factory Limit",
        key="export_control_factory_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0xB5,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        key="export_control_user_limit",
        register=0xB6,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_control_user_limit",
        register=0xB6,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X1,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_control_user_limit",
        register=0xB6,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
        scale=10,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="eps_mute",
        device_group="eps",
        register=0xB7,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | EPS,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Set Frequency",
        key="eps_set_frequency",
        device_group="eps",
        register=0xB8,
        scale={
            0: "50 Hz",
            1: "60 Hz",
        },
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Min SoC",
        key="eps_min_soc",
        native_unit_of_measurement=PERCENTAGE,
        device_group="eps",
        register=0xB8,
        internal=True,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Set Frequency",
        key="eps_set_frequency",
        device_group="eps",
        register=0xB9,
        scale={
            0: "50 Hz",
            1: "60 Hz",
        },
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Rated Output Power",
        key="inverter_power_type",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0xBA,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Language",
        key="language",
        register=0xBB,
        scale={
            0: "English",
            1: "Deutsch",
            2: "Francais",
            3: "Polskie",
            4: "Espanol",
            5: "Portugues",
            6: "Italiano",
            7: "Ukrainian",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        icon="mdi:translate-variant",
    ),
    SolaXModbusSensorEntityDescription(
        key="mppt",
        register=0xBC,
        allowedtypes=HYBRID | GEN4 | GEN5,
        modbus_max=99,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Main Breaker Current Limit",
        key="main_breaker_current_limit",
        register=0xD7,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Install Capacity",
        key="battery_install_capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        register=0xE8,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:battery-sync",
        blacklist=[
            "XRE",
        ],
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Model Number",
        key="inverter_model_number",
        register=0xE9,
        register_data_type=REGISTER_STR,
        wordcount=10,
        allowedtypes=AC | HYBRID | GEN3,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
        blacklist=[
            "XRE",
        ],
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Service",
        key="grid_service",
        register=0xFC,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        key="backup_gridcharge",
        register=0xFD,
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="backup_charge_start",
        register=0xFE,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="backup_charge_end",
        register=0x100,
        register_data_type=REGISTER_WORDS,
        wordcount=2,
        scale=value_function_gen23time,
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="WAS4777 Power Manager",
        key="was4777_power_manager",
        register=0x102,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="DRM Function Enable",
        key="drm_function_enable",
        register=0x102,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        key="cloud_control",
        register=0x103,
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="CT Type",
        key="ct_type",
        register=0x103,
        scale={
            0: "100 A",
            1: "200 A",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Global MPPT Function",
        key="global_mppt_function",
        register=0x104,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN3,
        blacklist=["PRI"],  # X1-FIT has no DC MPPT input
        icon="mdi:sun-compass",
    ),
    SolaXModbusSensorEntityDescription(
        key="shadow_fix_function_level_pv1_gmppt",
        register=0x104,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Service X3",
        key="grid_service_x3",
        register=0x105,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=AC | HYBRID | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Machine Type",
        key="machine_type",
        scale={
            1: "X1",
            3: "X3",
        },
        register=0x105,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        key="phase_power_balance_x3",
        register=0x106,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Machine Style",
        key="machine_style",
        scale={
            0: "Hybrid",
            1: "Fit",
        },
        register=0x107,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter Function",
        key="meter_function",
        register=0x108,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 ID",
        key="meter_1_id",
        register=0x109,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 ID",
        key="meter_2_id",
        register=0x10A,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaXModbusSensorEntityDescription(
        key="export_duration",
        register=0x10B,
        scale={
            4: "Default",
            900: "15 Minutes",
            1800: "30 Minutes",
            2700: "45 Minutes",
            3600: "60 Minutes",
            5400: "90 Minutes",
            7200: "120 Minutes",
        },
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="forcetime_period_1_max_capacity",
        register=0x10C,
        allowedtypes=AC | GEN3,
        blacklist=["PRI"],  # X1-FIT uses HYBRID register layout (0x10F) instead
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Auto Restart",
        key="eps_auto_restart",
        device_group="eps",
        register=0x10C,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=HYBRID | GEN3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        key="forcetime_period_2_max_capacity",
        register=0x10D,
        allowedtypes=AC | GEN3,
        blacklist=["PRI"],  # X1-FIT uses HYBRID register layout (0x110) instead
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="CT Meter Setting",
        key="ct_meter_setting",
        register=0x10E,
        scale={
            0: "Meter",
            1: "CT",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | GEN3,
        blacklist=["PRI"],  # X1-FIT uses HYBRID register layout (0x115) instead
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_charge_upper_soc",
        register=0x10E,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_to_ev_charger",
        register=0x10F,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="forcetime_period_1_max_capacity",
        register=0x10F,
        allowedtypes=HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="forcetime_period_2_max_capacity",
        register=0x110,
        allowedtypes=HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_cut_off_point_different",
        register=0x111,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_minimum_capacity_gridtied",
        register=0x112,
        allowedtypes=HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge Cut Off Voltage Grid Mode",
        key="discharge_cut_off_voltage_grid_mode",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x113,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Earth Detect X3",
        key="earth_detect_x3",
        register=0x114,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=AC | HYBRID | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        key="shadow_fix_function_level_pv2_gmppt",
        register=0x114,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="CT Meter Setting",
        key="ct_meter_setting",
        register=0x115,
        scale={
            0: "Meter",
            1: "CT",
        },
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaXModbusSensorEntityDescription(
        key="meter_1_direction",
        register=0x010B,
        scale={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="meter_2_direction",
        register=0x010C,
        scale={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="meter_1_direction",
        register=0x116,
        scale={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="meter_2_direction",
        register=0x117,
        scale={
            0: "Positive",
            1: "Negative",
        },
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="FVRT Function",
        key="fvrt_function",
        register=0x116,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="FVRT Vac Upper",
        key="fvrt_vac_upper",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x117,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="FVRT Vac Lower",
        key="fvrt_vac_lower",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x118,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Connection Mode",
        key="pv_connection_mode",
        register=0x11B,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Shut Down",
        key="shut_down",
        register=0x11C,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Micro Grid",
        key="micro_grid",
        register=0x11D,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        key="selfuse_mode_backup",
        register=0x11E,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="selfuse_backup_soc",
        native_unit_of_measurement=PERCENTAGE,
        register=0x11F,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="lease_mode",
        register=0x120,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="device_lock",
        register=0x121,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    ####
    #
    # Values need finding on Gen 5
    #
    ###
    SolaXModbusSensorEntityDescription(
        key="manual_mode_control",
        register=0x122,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="switch_on_soc",
        register=0x124,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="consume_off_power",
        register=0x125,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="switch_off_soc",
        register=0x126,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="minimum_per_on_signal",
        register=0x127,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="maximum_per_day_on",
        register=0x128,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="schedule",
        register=0x129,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="work_start_time_1",
        register=0x12A,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="work_end_time_1",
        register=0x12B,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="work_start_time_2",
        register=0x12C,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="work_end_time_2",
        register=0x12D,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="work_mode",
        register=0x12E,
        scale={0: "Disabled", 1: "Manual Mode", 2: "Smart Save"},
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="dry_contact_mode",
        register=0x12F,
        scale={
            0: "Load Management",
            1: "Generator Control",
        },
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    #####
    #
    # End of block where Values need finding on Gen 5
    #
    #####
    SolaXModbusSensorEntityDescription(
        key="parallel_setting",
        register=0x130,
        scale={0: "Free", 1: "Master", 2: "Slave"},
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_control",
        register=0x131,
        scale={
            0: "Disabled",
            1: "ATS Control",
            2: "Dry Contact",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_max_charge",
        register=0x132,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_start_method",
        register=0x140,
        scale={
            0: "Reference SOC",
            1: "Immediately",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_switch_on_soc",
        register=0x141,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_switch_off_soc",
        register=0x142,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_max_run_time",
        register=0x143,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_min_rest_time",
        register=0x145,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_start_time_1",
        register=0x146,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_stop_time_1",
        register=0x147,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_min_power",
        register=0x148,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_start_time_1",
        register=0x14F,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_stop_time_1",
        register=0x150,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_start_time_2",
        register=0x151,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_stop_time_2",
        register=0x152,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_limit_1",
        register=0x153,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        modbus_max=99,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_limit_1",
        register=0x153,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X1,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_limit_1",
        register=0x153,
        scale=0.1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_limit_2",
        register=0x154,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        modbus_max=99,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_limit_2",
        register=0x154,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X1,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_discharge_limit_2",
        register=0x154,
        scale=0.1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_charge_from_grid",
        register=0x155,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_charge_limit",
        register=0x156,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_max_soc",
        register=0x157,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="peakshaving_reserved_soc",
        register=0x158,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="ev_charger_address",
        register=0x15C,
        register_type=REG_HOLDING,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="adapt_box_g2_address",
        register=0x15E,
        register_type=REG_HOLDING,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="shadow_fix3_enable",
        register=0x15F,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=HYBRID | GEN5 | MPPT3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="ct_cycle_detection",
        register=0x160,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="eps_mode_without_battery",
        device_group="eps",
        register=0x161,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | EPS,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_start_time_1",
        register=0x162,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_stop_time_1",
        register=0x163,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_start_time_1",
        register=0x164,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_stop_time_1",
        register=0x165,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_time_2",
        register=0x166,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_start_time_2",
        register=0x167,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_stop_time_2",
        register=0x168,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_start_time_2",
        register=0x169,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_stop_time_2",
        register=0x16A,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge",
        register=0x16B,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_soc",
        register=0x16C,
        allowedtypes=AC | HYBRID | GEN4,
        internal=True,
    ),
    #####
    #
    # Gen5 Block
    #
    # Differs from Gen4 at 0x121 to 0x12F
    #
    #####
    SolaXModbusSensorEntityDescription(
        key="generator_charge_start_time_1",
        register=0x124,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_stop_time_1",
        register=0x125,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_start_time_1",
        register=0x126,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_stop_time_1",
        register=0x127,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_time_2",
        register=0x128,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_start_time_2",
        register=0x129,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_stop_time_2",
        register=0x12A,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_start_time_2",
        register=0x12B,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_discharge_stop_time_2",
        register=0x12C,
        scale=value_function_gen4time,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge",
        register=0x12D,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="generator_charge_soc",
        register=0x12E,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS 1 Battery Subsystem Number",
        key="bms_battery_subsystem_num",
        register=0x200,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN5,
    ),
    # V001.00 added VPP readback registers at 0x01A0+. Most fields are
    # mode-dependent, so only expose the stable mode plus mode 8/9 targets.
    SolaXModbusSensorEntityDescription(
        name="Remote Control Readback Mode",
        key="remotecontrol_readback_mode",
        register=0x1A0,
        register_type=REG_HOLDING,
        scale={
            0: "Disabled",
            1: "Power Control Mode",
            2: "Electric Quantity Target Control Mode",
            3: "SOC Target Control Mode",
            4: "Push Power - Positive/Negative Mode",
            5: "Push Power - Zero Mode",
            6: "Self-Consume - Charge/Discharge Mode",
            7: "Self-Consume - Charge Only Mode",
            8: "PV and BAT Individual Setting - Duration Mode",
            9: "PV and BAT Individual Setting - Target SOC Mode",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:transmission-tower",
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Mode 8 PV Power Limit Readback",
        key="remotecontrol_mode8_pv_power_limit_readback",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1A2,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Mode 8 Battery Power Target Readback",
        key="remotecontrol_mode8_battery_power_target_readback",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1A4,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:battery-sync",
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Mode 8 Timeout Readback",
        key="remotecontrol_mode8_timeout_readback",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1A6,
        register_type=REG_HOLDING,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:timer",
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Mode 8 Next Motion Readback",
        key="remotecontrol_mode8_next_motion_readback",
        register=0x1A7,
        register_type=REG_HOLDING,
        scale={
            0xA0: "Exit current VPP mode and switch to user work mode",
            0xA1: "Exit current VPP mode and switch to VPP mode 6",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:transmission-tower",
    ),
    # V001.00 dual-battery parameter readbacks. Write controls are intentionally
    # not created here; these disabled diagnostics only expose the inverter state.
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Charge Upper SoC Readback",
        key="dual_battery_1_charge_upper_soc_readback",
        native_unit_of_measurement=PERCENTAGE,
        register=0x400,
        register_type=REG_HOLDING,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Charge Upper SoC Readback",
        key="dual_battery_2_charge_upper_soc_readback",
        native_unit_of_measurement=PERCENTAGE,
        register=0x401,
        register_type=REG_HOLDING,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Charge Max Current Readback",
        key="dual_battery_1_charge_max_current_readback",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x402,
        register_type=REG_HOLDING,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Charge Max Current Readback",
        key="dual_battery_2_charge_max_current_readback",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x403,
        register_type=REG_HOLDING,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Discharge Max Current Readback",
        key="dual_battery_1_discharge_max_current_readback",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x404,
        register_type=REG_HOLDING,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Discharge Max Current Readback",
        key="dual_battery_2_discharge_max_current_readback",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x405,
        register_type=REG_HOLDING,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Expansion Readback",
        key="dual_battery_1_expansion_readback",
        register=0x406,
        register_type=REG_HOLDING,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Expansion Readback",
        key="dual_battery_2_expansion_readback",
        register=0x407,
        register_type=REG_HOLDING,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating Enable Readback",
        key="dual_battery_1_heating_enable_readback",
        register=0x408,
        register_type=REG_HOLDING,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating Enable Readback",
        key="dual_battery_2_heating_enable_readback",
        register=0x409,
        register_type=REG_HOLDING,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating Level Readback",
        key="dual_battery_1_heating_level_readback",
        register=0x40A,
        register_type=REG_HOLDING,
        scale={
            0: "Low",
            1: "Medium",
            2: "High",
        },
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating Level Readback",
        key="dual_battery_2_heating_level_readback",
        register=0x40B,
        register_type=REG_HOLDING,
        scale={
            0: "Low",
            1: "Medium",
            2: "High",
        },
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P1 Start Minute Readback",
        key="dual_battery_1_heating_period_1_start_minute_readback",
        register=0x40C,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P1 Start Hour Readback",
        key="dual_battery_1_heating_period_1_start_hour_readback",
        register=0x40C,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P1 Stop Minute Readback",
        key="dual_battery_1_heating_period_1_end_minute_readback",
        register=0x40D,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P1 Stop Hour Readback",
        key="dual_battery_1_heating_period_1_end_hour_readback",
        register=0x40D,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P2 Start Minute Readback",
        key="dual_battery_1_heating_period_2_start_minute_readback",
        register=0x40E,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P2 Start Hour Readback",
        key="dual_battery_1_heating_period_2_start_hour_readback",
        register=0x40E,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P2 Stop Minute Readback",
        key="dual_battery_1_heating_period_2_end_minute_readback",
        register=0x40F,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 1 Heating P2 Stop Hour Readback",
        key="dual_battery_1_heating_period_2_end_hour_readback",
        register=0x40F,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P1 Start Minute Readback",
        key="dual_battery_2_heating_period_1_start_minute_readback",
        register=0x410,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P1 Start Hour Readback",
        key="dual_battery_2_heating_period_1_start_hour_readback",
        register=0x410,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P1 Stop Minute Readback",
        key="dual_battery_2_heating_period_1_end_minute_readback",
        register=0x411,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P1 Stop Hour Readback",
        key="dual_battery_2_heating_period_1_end_hour_readback",
        register=0x411,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P2 Start Minute Readback",
        key="dual_battery_2_heating_period_2_start_minute_readback",
        register=0x412,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P2 Start Hour Readback",
        key="dual_battery_2_heating_period_2_start_hour_readback",
        register=0x412,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P2 Stop Minute Readback",
        key="dual_battery_2_heating_period_2_end_minute_readback",
        register=0x413,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8H,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Dual Battery 2 Heating P2 Stop Hour Readback",
        key="dual_battery_2_heating_period_2_end_hour_readback",
        register=0x413,
        register_type=REG_HOLDING,
        register_data_type=REGISTER_U8L,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    #####
    #
    # Input
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage",
        key="inverter_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x0,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current",
        key="inverter_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x1,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power",
        key="inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power",
        key="inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 1",
        key="pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x3,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 2",
        key="pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x4,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 1",
        key="pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x5,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 2",
        key="pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x6,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency",
        key="inverter_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x7,
        scale=0.01,
        rounding=2,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x8,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x8,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6 | X1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x8,
        modbus_max=99,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6 | X3,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x8,
        modbus_min=100,  # Technically undocumented, but seems to work fine.
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6 | X3,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x9,
        scale={
            0: "Waiting",
            1: "Checking",
            2: "Normal Mode",
            3: "Off Mode",
            4: "Permanent Fault Mode",
            5: "Update Mode",
            6: "EPS Check Mode",
            7: "EPS Mode",
            8: "Self Test",
            9: "Idle Mode",
            10: "Standby",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        icon="mdi:run",
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x9,
        scale={
            0: "Waiting",
            1: "Checking",
            2: "Normal Mode",
            3: "Fault",
            4: "Permanent Fault Mode",
            5: "Update Mode",
            6: "Off-Grid Waiting",
            7: "Off-Grid",
            8: "Self Test",
            9: "Idle Mode",
            10: "Standby",
            20: "Normal (R)",
            21: "TOU Self use",
            22: "TOU Charging",
            23: "TOU Discharging",
            24: "TOU Battery hold",
            25: "TOU Peak Shaving",
            26: "Normal Mode (Gen)",
            27: "Waiting Charge Mode",
            28: "Normal Mode SS",
            41: "Normal Mode (R-1)",  # 40 + n: remote control mode n active; 41 and 48 observed, others inferred
            42: "Normal Mode (R-2)",
            43: "Normal Mode (R-3)",
            44: "Normal Mode (R-4)",
            45: "Normal Mode (R-5)",
            46: "Normal Mode (R-6)",
            47: "Normal Mode (R-7)",
            48: "Normal Mode (R-8)",
            49: "Normal Mode (R-9)",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:run",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xA,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xB,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Time Count Down",
        key="time_count_down",
        entity_registry_enabled_default=False,
        register=0x13,
        scale=0.001,
        rounding=0,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        icon="mdi:timer",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Voltage Charge",
        key="battery_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x14,
        scale=0.01,
        rounding=2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Voltage Charge",
        key="battery_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x14,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Voltage Charge",
        key="battery_1_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x14,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Current Charge",
        key="battery_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x15,
        scale=0.01,
        rounding=2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN2,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Current Charge",
        key="battery_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x15,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Current Charge",
        key="battery_1_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x15,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Power Charge",
        key="battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x16,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Power Charge",
        key="battery_1_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x16,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        read_scale_exceptions=CHARGE_SCALE_EXCEPTIONS,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Temperature Board Charge",
        key="temperature_board_charge",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x17,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Connect State",
        key="bms_connect_state",
        entity_registry_enabled_default=False,
        register=0x17,
        scale={
            0: "Disconnected",
            1: "Connected",
        },
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5,
        icon="mdi:state-machine",
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Connect State",
        key="bms_connect_state",
        entity_registry_enabled_default=False,
        register=0x17,
        scale={
            0: "Connected",
            1: "Disconnected",
        },
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN6,
        icon="mdi:state-machine",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x18,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Temperature",
        key="battery_1_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x18,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Temperature Boost Charge",
        key="temperature_boost_charge",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x19,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BDC Status",
        key="bdc_status",
        register=0x19,
        scale={
            0: "Discharge",
            1: "Charge",
            2: "Stop",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Status",
        key="grid_status",
        entity_registry_enabled_default=False,
        register=0x1A,
        scale={
            0: "OnGrid",
            1: "OffGrid",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:transmission-tower",
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Count",
        key="mppt_count",
        register=0x1B,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Capacity",
        key="battery_capacity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1C,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Capacity",
        key="battery_capacity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_battery_capacity_gen5,
        dependency_selector=battery_capacity_dependencies,
        depends_on=["battery_total_capacity_charge", "battery_1_capacity_charge", "battery_2_capacity_charge"],
        optional_depends_on=["bms_battery_capacity", "bms_2_battery_capacity"],
        modbus_max=99,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Capacity",
        key="battery_1_capacity_charge",
        native_unit_of_measurement=PERCENTAGE,
        register=0x1C,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Output Energy Total",
        key="battery_output_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-down",
        register=0x1D,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Output Energy Total",  # Need revisit these
        key="battery_output_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-down",
        register=0x1D,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Output Energy Total",  # Need revisit these
        key="battery_output_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-down",
        register=0x1D,
        register_type=REG_INPUT,
        scale=0.001,
        rounding=3,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        modbus_max=99,
        allowedtypes=AC | HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Total",
        key="battery_input_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-up",
        register=0x20,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Output Energy Today",
        key="battery_output_energy_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:battery-arrow-down",
        register=0x20,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U16,
        scale=0.1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Total",
        key="battery_input_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-up",
        register=0x21,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Total",  # Need revisit this
        key="battery_input_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-up",
        register=0x21,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Total",  # Need revisit this
        key="battery_input_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,  # 1300
        icon="mdi:battery-arrow-up",
        register=0x21,
        register_type=REG_INPUT,
        scale=0.001,
        rounding=3,
        register_data_type=REGISTER_U32,  # REGISTER_ULSB16MSB16,
        entity_registry_enabled_default=False,
        modbus_max=99,
        allowedtypes=AC | HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Package Number",
        key="battery_package_number",
        register=0x22,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery State of Health",
        key="battery_state_of_health",
        icon="mdi:battery-heart",
        register=0x23,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        native_unit_of_measurement=PERCENTAGE,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Today",
        key="battery_input_energy_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:battery-arrow-up",
        register=0x23,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Charge Max Current",
        key="bms_charge_max_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_registry_enabled_default=False,
        register=0x24,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Charge Max Current",
        key="bms_charge_max_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_registry_enabled_default=False,
        register=0x24,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Discharge Max Current",
        key="bms_discharge_max_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_registry_enabled_default=False,
        register=0x25,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Discharge Max Current",
        key="bms_discharge_max_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_registry_enabled_default=False,
        register=0x25,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Total Energy",
        key="bms_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        register=0x26,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Total Energy",
        key="bms_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        register=0x26,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 4",
        key="pv_voltage_4",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x28,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT4 | MPPT5 | MPPT6,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 4",
        key="pv_voltage_4",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x28,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | MPPT4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 5",
        key="pv_voltage_5",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x29,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT5 | MPPT6,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 6",
        key="pv_voltage_6",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x2A,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT6,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x2A,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | MPPT3 | MPPT4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 4",
        key="pv_current_4",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x2B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT4 | MPPT5 | MPPT6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 4",
        key="pv_current_4",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x2B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | MPPT4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x2B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | MPPT3 | MPPT4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 5",
        key="pv_current_5",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x2C,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT5 | MPPT6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x2C,
        register_type=REG_INPUT,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | MPPT3 | MPPT4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 6",
        key="pv_current_6",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x2D,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 4",
        key="pv_power_4",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x2E,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | MPPT4 | MPPT5 | MPPT6,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 4",
        key="pv_power_4",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x2E,
        register_type=REG_INPUT,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | MPPT4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 4",
        key="pv_voltage_4",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x2E,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | MPPT4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 5",
        key="pv_power_5",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x2F,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | MPPT5 | MPPT6,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 4",
        key="pv_current_4",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x2F,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | MPPT4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 6",
        key="pv_power_6",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x30,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | MPPT6,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 4",
        key="pv_power_4",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x30,
        register_type=REG_INPUT,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | MPPT4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x32,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total On-Grid Power",
        key="ongrid_power_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x34,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        icon="mdi:home-lightning-bolt",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Off-Grid Power",
        key="offgrid_power_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="eps",
        register=0x36,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | EPS,
        modbus_min=100,
        icon="mdi:home-lightning-bolt",
    ),
    # "Total Battery Power Charge" excludes GEN4 intentionally as
    # they are always single battery, so uses base register 0x16.
    SolaXModbusSensorEntityDescription(
        name="Total Battery Power Charge",
        key="battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x38,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery System Installed Capacity",
        key="battery_system_installed_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        register=0x3A,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        icon="mdi:battery",
    ),
    # "Battery Capacity" excludes GEN4 intentionally as they
    # are always single battery, so uses base register 0x1C.
    SolaXModbusSensorEntityDescription(
        name="Battery Capacity",
        key="battery_capacity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x3C,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
    ),
    # "Battery State of Health" excludes GEN4 intentionally as they
    # are always single battery, so uses base register 0xBF.
    SolaXModbusSensorEntityDescription(
        name="Battery State of Health",
        key="battery_soh",
        native_unit_of_measurement=PERCENTAGE,
        register=0x3D,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power",
        key="meter_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,  # Earlier generations had only one meter
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x46,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Measured Power",
        key="meter_1_measured_power",  # Newer generations have two meters
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x46,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export Total",
        key="grid_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x48,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN | GEN2,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Import Total",
        key="grid_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x4A,
        register_data_type=REGISTER_U32,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN | GEN2,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Import Total",
        key="meter_1_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x4A,
        register_data_type=REGISTER_U32,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Export Total",
        key="meter_1_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x48,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Voltage",
        key="eps_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        device_group="eps",
        register=0x4C,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X1 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Current",
        key="eps_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="eps",
        register=0x4D,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X1 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power",
        key="eps_power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_group="eps",
        register=0x4E,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | X1 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Frequency",
        key="eps_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="eps",
        register=0x4F,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Solar Energy",
        key="today_s_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x50,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Yield",
        key="today_s_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x50,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Solar Energy",
        key="total_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x52,
        scale=0.001,
        rounding=3,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x52,
        scale=0.1,
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=HYBRID | GEN3 | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x52,
        scale=0.1,
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x52,
        scale=0.001,
        rounding=3,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        key="lock_state",
        register=0x54,
        scale={
            0: "Locked",
            1: "Unlocked",
            2: "Unlocked - Advanced",
        },
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Bus Volt",
        key="bus_volt",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        entity_registry_enabled_default=False,
        register=0x66,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="DC Fault Val",
        key="dc_fault_val",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        entity_registry_enabled_default=False,
        register=0x67,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Overload Fault Val",
        key="overload_fault_val",
        register=0x68,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        icon="mdi:alert-circle",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Volt Fault Val",
        key="battery_volt_fault_val",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x69,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L1",
        key="inverter_voltage_l1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x6A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L1",
        key="inverter_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x6B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power L1",
        key="inverter_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x6C,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L1",
        key="inverter_frequency_l1",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x6D,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L2",
        key="inverter_voltage_l2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x6E,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L2",
        key="inverter_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x6F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Yield",
        key="today_s_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x70,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN2,
        blacklist=[
            "U50EC",
        ],
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power L2",
        key="inverter_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x70,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L2",
        key="inverter_frequency_l2",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x71,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L3",
        key="inverter_voltage_l3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x72,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L3",
        key="inverter_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x73,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power L3",
        key="inverter_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x74,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L3",
        key="inverter_frequency_l3",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x75,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Voltage L1",
        key="eps_voltage_l1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        device_group="eps",
        register=0x76,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Current L1",
        key="eps_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="eps",
        register=0x77,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power Active L1",
        key="eps_power_active_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="eps",
        register=0x78,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power L1",
        key="eps_power_l1",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_group="eps",
        register=0x79,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Voltage L2",
        key="eps_voltage_l2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        device_group="eps",
        register=0x7A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Current L2",
        key="eps_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="eps",
        register=0x7B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power Active L2",
        key="eps_power_active_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="eps",
        register=0x7C,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power L2",
        key="eps_power_l2",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_group="eps",
        register=0x7D,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Voltage L3",
        key="eps_voltage_l3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        device_group="eps",
        register=0x7E,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Current L3",
        key="eps_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="eps",
        register=0x7F,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power Active L3",
        key="eps_power_active_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="eps",
        register=0x80,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power L3",
        key="eps_power_l3",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_group="eps",
        register=0x81,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | X3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power L1",
        key="measured_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x82,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power L2",
        key="measured_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x84,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power L3",
        key="measured_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x86,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=HYBRID | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Mode Runtime",
        key="grid_mode_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        register=0x88,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID,
        icon="mdi:timer",
    ),
    SolaXModbusSensorEntityDescription(
        name="Mode Runtime",
        key="eps_mode_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_group="eps",
        register=0x8A,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | EPS,
        icon="mdi:timer",
    ),
    SolaXModbusSensorEntityDescription(
        name="Normal Runtime",
        key="normal_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        entity_registry_enabled_default=False,
        register=0x8C,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3,
        icon="mdi:timer",
    ),
    SolaXModbusSensorEntityDescription(
        name="Yield Total",
        key="eps_yield_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_group="eps",
        register=0x8E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN2 | GEN4 | GEN5 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Yield Total",
        key="eps_yield_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_group="eps",
        register=0x8E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=AC | HYBRID | GEN3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Yield Total",
        key="eps_yield_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_group="eps",
        register=0x8E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Yield Total",
        key="eps_yield_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_group="eps",
        register=0x8E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        modbus_max=99,
        allowedtypes=HYBRID | GEN6 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Yield Today",
        key="eps_yield_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_group="eps",
        register=0x90,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="E Charge Today",
        key="e_charge_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x91,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="E Charge Total",
        key="e_charge_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        register=0x92,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Solar Energy",
        key="total_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x94,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Solar Energy",
        key="total_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x94,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Solar Energy",
        key="total_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x94,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.001,
        rounding=3,
        modbus_max=99,
        allowedtypes=AC | HYBRID | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Solar Energy",
        key="today_s_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x96,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Export Today",
        key="meter_1_export_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        register=0x98,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Import Today",
        key="meter_1_import_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x9A,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_export_limit",
        register=0x9C,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="EV Charger Communication State",
        key="ev_charger_communication_state",
        register=0xA0,
        register_type=REG_INPUT,
        scale={
            0: "Disconnected",
            1: "Connected",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Adapter Box Communication State",
        key="adapt_box_communication_state",
        register=0xA1,
        register_type=REG_INPUT,
        scale={
            0: "Disconnected",
            1: "Connected",
        },
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        modbus_min=100,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Max Charge Power",
        key="battery_max_charge_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xA2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_DEFAULT,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Max Discharge Power",
        key="battery_max_discharge_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xA4,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_DEFAULT,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:battery-charging-low",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Max Charge Rate",
        key="bms_max_charge",
        value_function=value_function_bms_max_charge,
        depends_on=["battery_voltage_charge"],
        depends_on_any=[
            ("bms_charge_max_current", "battery_charge_max_current"),
        ],
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        scan_group=SCAN_GROUP_DEFAULT,
        allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4,
        icon="mdi:battery-charging-high",
        dependency_selector=bms_charge_dependencies,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 Max Charge Rate",
        key="bms_max_charge",
        value_function=value_function_bms_1_max_charge,
        depends_on=["battery_1_voltage_charge", "battery_2_voltage_charge"],
        depends_on_any=[("bms_charge_max_current", "battery_charge_max_current")],
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        scan_group=SCAN_GROUP_DEFAULT,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
        dependency_selector=bms_1_charge_dependencies,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Max Charge Rate",
        key="bms_2_max_charge",
        value_function=value_function_bms_2_max_charge,
        depends_on=["battery_2_voltage_charge", "battery_1_voltage_charge"],
        depends_on_any=[("bms_2_charge_max_current", "battery_charge_max_current")],
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        scan_group=SCAN_GROUP_DEFAULT,
        rounding=3,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:battery-charging-high",
        dependency_selector=bms_2_charge_dependencies,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Measured Power",
        key="meter_2_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xA8,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Export Total",
        key="meter_2_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0xAA,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_registry_enabled_default=False,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Import Total",
        key="meter_2_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0xAC,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_registry_enabled_default=False,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Export Today",
        key="meter_2_export_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0xAE,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_registry_enabled_default=False,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Import Today",
        key="meter_2_import_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0xB0,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_registry_enabled_default=False,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Measured Power L1",
        key="meter_2_measured_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xB2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Measured Power L2",
        key="meter_2_measured_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xB4,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Measured Power L3",
        key="meter_2_measured_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xB6,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Communication State",
        key="meter_1_communication_state",
        register=0xB8,
        register_type=REG_INPUT,
        scale={
            0: "Communication Error",
            1: "Normal",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Communication State",
        key="meter_2_communication_state",
        register=0xB9,
        register_type=REG_INPUT,
        scale={
            0: "Communication Error",
            1: "Normal",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temp High",
        key="battery_temp_high",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xBA,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temp Low",
        key="battery_temp_low",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xBB,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Cell Voltage High",
        key="cell_voltage_high",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xBC,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.001,
        rounding=3,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Cell Voltage Low",
        key="cell_voltage_low",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xBD,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.001,
        rounding=3,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Voltage Cell Difference",
        key="battery_voltage_cell_difference",
        value_function=value_function_battery_voltage_cell_difference,
        depends_on=["cell_voltage_high", "cell_voltage_low"],
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        rounding=3,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery State of Health",
        key="battery_soh",
        icon="mdi:battery-heart",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xBF,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery State of Health",
        key="battery_soh",
        icon="mdi:battery-heart",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xBF,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        modbus_max=99,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 1 State of Health",
        key="battery_1_soh",
        icon="mdi:battery-heart",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xBF,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power Total",
        key="grid_reactive_power_total",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC0,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        modbus_max=99,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power Total",
        key="grid_reactive_power_total",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xD2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        modbus_min=100,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power L1",
        key="grid_reactive_power_l1",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_max=99,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power L1",
        key="grid_reactive_power_l1",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xDE,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power L2",
        key="grid_reactive_power_l2",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_max=99,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power L2",
        key="grid_reactive_power_l2",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xE0,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power L3",
        key="grid_reactive_power_l3",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC3,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_max=99,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Reactive Power L3",
        key="grid_reactive_power_l3",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xD4,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        modbus_min=100,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Power Factor Total",
        key="grid_power_factor_total",
        native_unit_of_measurement=PERCENTAGE,
        register=0xC4,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Power Factor L1",
        key="grid_power_factor_l1",
        native_unit_of_measurement=PERCENTAGE,
        register=0xC5,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Power Factor L2",
        key="grid_power_factor_l2",
        native_unit_of_measurement=PERCENTAGE,
        register=0xC6,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Power Factor L3",
        key="grid_power_factor_l3",
        native_unit_of_measurement=PERCENTAGE,
        register=0xC7,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Frequency",
        key="grid_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC8,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage",
        key="grid_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC9,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage L1",
        key="grid_voltage_l1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xCA,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage L2",
        key="grid_voltage_l2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xCB,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage L3",
        key="grid_voltage_l3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xCC,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Current Total",
        key="grid_current_total",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xCD,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Current L1",
        key="grid_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xCE,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Current L2",
        key="grid_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xCF,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Current L3",
        key="grid_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xD0,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | X3,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Modbus Power Control",
        key="modbus_power_control",
        register=0x100,
        register_type=REG_INPUT,
        scale={
            0: "Disabled",
            1: "Enabled Power Control",
            2: "Enabled Quantity Control",
            3: "Enabled SOC Target Control",
            4: "Push Power - P/N Mode",
            5: "Push Power - Zero Mode",
            6: "Self Consume - C/D Mode",
            7: "Self Consume - Charge Only Mode",
            8: "Individual Setting - Duration Mode",
            9: "Individual Setting - Target SOC Mode",
        },
        icon="mdi:dip-switch",
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Target Finish Flag",
        key="target_finish_flag",
        register=0x101,
        register_type=REG_INPUT,
        scale={
            0: "Unfinished",
            1: "Finished",
        },
        icon="mdi:bullseye-arrow",
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power Target",
        key="active_power_target",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x102,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power Target",
        key="reactive_power_target",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x104,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power Real",
        key="active_power_real",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x106,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power Real",
        key="reactive_power_real",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x108,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power Upper",
        key="active_power_upper",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x10A,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power Lower",
        key="active_power_lower",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x10C,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Min Esc Voltage",
        key="eps_min_esc_voltage",
        device_group="eps",
        register=0x10D,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=HYBRID | GEN3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Min Esc SoC",
        key="eps_min_esc_soc",
        device_group="eps",
        register=0x10E,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=HYBRID | GEN3 | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power Upper",
        key="reactive_power_upper",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x10E,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power Lower",
        key="reactive_power_lower",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x110,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge Discharge Power",
        key="charge_discharge_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        register=0x114,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
    ),
    SolaXModbusSensorEntityDescription(
        name="Chargeable Battery Energy",
        key="chargeable_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        register=0x116,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Remaining Battery Energy",
        key="remaining_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        register=0x118,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        modbus_max=99,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Remaining Battery Energy",
        key="remaining_battery_capacity",
        value_function=value_function_remaining_battery_capacity,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        depends_on=[
            "bms_battery_capacity",
            "bms_2_battery_capacity",
            "chargeable_battery_capacity",
        ],
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x122,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID | GEN5 | MPPT3 | MPPT4 | MPPT5 | MPPT6,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x122,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | MPPT3 | MPPT4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x123,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | MPPT3 | MPPT4 | MPPT5 | MPPT6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x123,
        scale=0.1,
        register_type=REG_INPUT,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | MPPT3 | MPPT4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x124,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | MPPT3 | MPPT4 | MPPT5 | MPPT6,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x124,
        register_type=REG_INPUT,
        modbus_min=100,
        allowedtypes=HYBRID | GEN6 | MPPT3 | MPPT4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Voltage Charge",
        key="battery_2_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x127,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Current Charge",
        key="battery_2_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x128,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN5 | GEN6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Power Charge",
        key="battery_2_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x129,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID | GEN5 | GEN6,
        read_scale_exceptions=CHARGE_SCALE_EXCEPTIONS,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Capacity",
        key="battery_2_capacity_charge",
        native_unit_of_measurement=PERCENTAGE,
        register=0x12D,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Total Capacity",
        key="battery_total_capacity_charge",
        native_unit_of_measurement=PERCENTAGE,
        register=0x12E,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN5 | GEN6,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Temperature",
        key="battery_2_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x131,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Charge Max Current",
        key="bms_2_charge_max_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_registry_enabled_default=False,
        register=0x309,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Discharge Max Current",
        key="bms_2_discharge_max_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_registry_enabled_default=False,
        register=0x30A,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 Total Energy",
        key="bms_2_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        register=0x30B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery 2 State of Health",
        key="battery_2_soh",
        icon="mdi:battery-heart",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x311,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        modbus_min=100,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
    ),
    SolaXModbusSensorEntityDescription(
        key="feedin_on_power",
        register=0x123,
        allowedtypes=AC | HYBRID | GEN4 | GEN5,
        internal=True,
    ),
    #####
    #
    # Input - Parallel Mode
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Inverter Count",
        key="pm_inverter_count",
        device_group="pm",
        register=0x1DD,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power L1",
        key="pm_activepower_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x1E0,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power L2",
        key="pm_activepower_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x1E2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Active Power L3",
        key="pm_activepower_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x1E4,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Inverter Power",
        key="pm_total_inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_pm_total_inverter_power,
        device_group="pm",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        depends_on=["pm_activepower_l1", "pm_activepower_l2", "pm_activepower_l3", "parallel_setting"],
        icon="mdi:home-lightning-bolt",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total PV Power",
        key="pm_total_pv_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_pm_total_pv_power,
        device_group="pm",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        depends_on=["pm_pv_power_1", "pm_pv_power_2", "parallel_setting"],
        optional_depends_on=["pm_pv_power_total"],
        icon="mdi:solar-power",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total House Load",
        key="pm_total_house_load",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        external_override="external_house_load",
        value_function=value_function_pm_total_house_load,
        device_group="pm",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        depends_on=["pm_total_inverter_power", "measured_power", "parallel_setting"],
        optional_depends_on=["pm_total_pv_power", "pm_battery_power_charge", "remotecontrol_active_power"],
        icon="mdi:home-lightning-bolt",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Reactive Power",
        key="pm_total_reactive_or_apparentpower",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_pm_total_reactive_or_apparentpower,
        device_group="pm",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        depends_on=[
            "pm_reactive_or_apparentpower_l1",
            "pm_reactive_or_apparentpower_l2",
            "pm_reactive_or_apparentpower_l3",
            "parallel_setting",
        ],
        icon="mdi:flash",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Inverter Current",
        key="pm_total_inverter_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_pm_total_inverter_current,
        device_group="pm",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        depends_on=["pm__current_l1", "pm__current_l2", "pm__current_l3", "parallel_setting"],
        icon="mdi:current-ac",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total PV Current",
        key="pm_total_pv_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_pm_total_pv_current,
        device_group="pm",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        depends_on=["pm_pv_current_1", "pm_pv_current_2", "parallel_setting"],
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power L1",
        key="pm_reactive_or_apparentpower_l1",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x1E6,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power L2",
        key="pm_reactive_or_apparentpower_l2",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x1E8,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Reactive Power L3",
        key="pm_reactive_or_apparentpower_l3",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x1EA,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L1",
        key="pm__current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x1EC,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L2",
        key="pm__current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x1EE,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L3",
        key="pm__current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x1F0,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
    ),
    # Note: Spec says pm_pv_power_* registers are unsigned. However in practice they seem to be
    # signed numbers that occasionally read slightly negative values. Handle this cleanly by
    # by treating as signed and clamping to min of 0 (#2274). A system with >2GW PV is unlikely!
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pm_pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x1F2,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=scale_function_clamp_positive,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pm_pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x1F4,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=scale_function_clamp_positive,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 1",
        key="pm_pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x1F6,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 2",
        key="pm_pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x1F8,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Power Charge",
        key="pm_battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x1FA,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Current Charge",
        key="pm_battery_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x1FC,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge Power Limit",
        key="pm_charge_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x1FE,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:battery-arrow-up",
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge Power Limit",
        key="pm_discharge_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x200,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        icon="mdi:battery-arrow-down",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Raw Total",
        key="pm_pv_power_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x202,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=scale_function_clamp_positive,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_min=100,
        icon="mdi:solar-power",
    ),
    # PM I2 Inverter
    SolaXModbusSensorEntityDescription(
        name="I2 Active Power L1",
        key="pm_i2_activepower_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x204,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Active Power L2",
        key="pm_i2_activepower_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x205,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Active Power L3",
        key="pm_i2_activepower_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x206,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Reactive or Apparent Power L1",
        key="pm_i2_reactive_or_apparentpower_l1",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x207,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Reactive or Apparent Power L2",
        key="pm_i2_reactive_or_apparentpower_l2",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x208,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Reactive or Apparent Power L3",
        key="pm_i2_reactive_or_apparentpower_l3",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x209,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Inverter Current L1",
        key="pm_i2_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x20A,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Inverter Current L2",
        key="pm_i2_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x20B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Inverter Current L3",
        key="pm_i2_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x20C,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 PV Power 1",
        key="pm_i2_pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x20D,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 PV Power 2",
        key="pm_i2_pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x20E,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 PV Voltage 1",
        key="pm_i2_pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x20F,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 PV Voltage 2",
        key="pm_i2_pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x210,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 PV Current 1",
        key="pm_i2_pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x211,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 PV Current 2",
        key="pm_i2_pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x212,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Battery Power Charge",
        key="pm_i2_battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x213,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Battery Voltage Charge",
        key="pm_i2_battery_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        device_group="pm",
        register=0x214,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Battery Current Charge",
        key="pm_i2_battery_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x215,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="I2 Battery Capacity",
        key="pm_i2_battery_capacity_charge",
        native_unit_of_measurement=PERCENTAGE,
        device_group="pm",
        register=0x219,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    # PM I3 Inverter
    SolaXModbusSensorEntityDescription(
        name="I3 Active Power L1",
        key="pm_i3_activepower_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x21E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Active Power L2",
        key="pm_i3_activepower_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x21F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Active Power L3",
        key="pm_i3_activepower_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="pm",
        register=0x220,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Reactive or Apparent Power L1",
        key="pm_i3_reactive_or_apparentpower_l1",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x221,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Reactive or Apparent Power L2",
        key="pm_i3_reactive_or_apparentpower_l2",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x222,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Reactive or Apparent Power L3",
        key="pm_i3_reactive_or_apparentpower_l3",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        device_group="pm",
        register=0x223,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Inverter Current L1",
        key="pm_i3_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x224,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Inverter Current L2",
        key="pm_i3_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x225,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Inverter Current L3",
        key="pm_i3_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x226,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 PV Power 1",
        key="pm_i3_pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x227,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 PV Power 2",
        key="pm_i3_pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x228,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 PV Voltage 1",
        key="pm_i3_pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x229,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 PV Voltage 2",
        key="pm_i3_pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x22A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 PV Current 1",
        key="pm_i3_pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x22B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 PV Current 2",
        key="pm_i3_pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x22C,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Battery Power Charge",
        key="pm_i3_battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        device_group="pm",
        register=0x22D,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Battery Voltage Charge",
        key="pm_i3_battery_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        device_group="pm",
        register=0x22E,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Battery Current Charge",
        key="pm_i3_battery_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        device_group="pm",
        register=0x22F,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="I3 Battery Capacity",
        key="pm_i3_battery_capacity_charge",
        native_unit_of_measurement=PERCENTAGE,
        device_group="pm",
        register=0x233,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6 | PM,
        modbus_max=99,
    ),
    #####
    #
    # Computed
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Grid Feed-in Power",
        key="measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_select_measured_power,
        external_override="external_measured_power",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_measured_power"],
        optional_depends_on=["generator_control", "meter_2_measured_power"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Feed-in Power",
        key="measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_measured_power,
        external_override="external_measured_power",
        allowedtypes=AC | HYBRID | GEN | GEN2,
        depends_on=["meter_measured_power"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Power",
        key="generator_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_select_generator_power,
        external_override="external_generator_power",
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_measured_power"],
        optional_depends_on=["generator_control", "meter_2_measured_power"],
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export",
        key="grid_export",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_grid_export,
        allowedtypes=AC | HYBRID,
        depends_on=["measured_power"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Import",
        key="grid_import",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_grid_import,
        allowedtypes=AC | HYBRID,
        depends_on=["measured_power"],
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export Today",
        key="today_s_export_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_grid_export_today,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_export_today"],
        optional_depends_on=["generator_control", "meter_2_export_today"],
        icon="mdi:home-export-outline",
        suggested_display_precision=1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Import Today",
        key="today_s_import_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_grid_import_today,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_import_today"],
        optional_depends_on=["generator_control", "meter_2_import_today"],
        icon="mdi:home-import-outline",
        suggested_display_precision=1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export Total",
        key="grid_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_grid_export_total,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_export_total"],
        optional_depends_on=["generator_control", "meter_2_export_total"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Import Total",
        key="grid_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_grid_import_total,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_import_total"],
        optional_depends_on=["generator_control", "meter_2_import_total"],
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Export Today",
        key="generator_export_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_generator_export_today,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_export_today"],
        optional_depends_on=["generator_control", "meter_2_export_today"],
        icon="mdi:home-export-outline",
        suggested_display_precision=1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Import Today",
        key="generator_import_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_generator_import_today,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_import_today"],
        optional_depends_on=["generator_control", "meter_2_import_today"],
        icon="mdi:home-import-outline",
        suggested_display_precision=1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Export Total",
        key="generator_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_generator_export_total,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_export_total"],
        optional_depends_on=["generator_control", "meter_2_export_total"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Import Total",
        key="generator_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_function=value_function_meter_select_generator_import_total,
        allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        depends_on=["meter_1_import_total"],
        optional_depends_on=["generator_control", "meter_2_import_total"],
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power",
        key="inverter_power",
        value_function=value_function_inverter_power_x3,
        depends_on=["inverter_power_l1", "inverter_power_l2", "inverter_power_l3"],
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID | GEN5 | GEN6 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        value_function=value_function_pv_power_total,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=HYBRID | GEN | GEN2 | GEN3,
        blacklist=["PRI"],  # X1-FIT has no DC PV input
        depends_on=[
            "pv_power_1",
            "pv_power_2",
            "pv_power_3",
            "pv_power_4",
            "pv_power_5",
            "pv_power_6",
        ],
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        value_function=value_function_pv_power_total,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        modbus_max=99,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        depends_on=[
            "pv_power_1",
            "pv_power_2",
            "pv_power_3",
            "pv_power_4",
            "pv_power_5",
            "pv_power_6",
        ],
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="House Load",
        key="house_load",
        value_function=value_function_house_load,
        depends_on=["inverter_power", "measured_power"],
        external_override="external_house_load",
        optional_depends_on=["generator_power"],
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID,
        icon="mdi:home-lightning-bolt",
    ),
    SolaXModbusSensorEntityDescription(
        name="House Load Alt",
        key="house_load_alt",
        value_function=value_function_house_load_alt,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID,
        entity_registry_enabled_default=False,
        depends_on=[
            "pv_power_total",
            "battery_power_charge",
            "measured_power",
        ],
        external_override="external_house_load",
        optional_depends_on=["generator_power"],
        icon="mdi:home-lightning-bolt",
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Autorepeat Remaining",
        key="remotecontrol_autorepeat_remaining",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_remotecontrol_autorepeat_remaining,
        depends_on=["_repeatUntil"],
        recompute_each_poll=True,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:home-clock",
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Current PV Power Limit",
        key="remotecontrol_current_pv_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_remotecontrol_current_pv_power_limit,
        depends_on=[],
        allow_none=True,
        recompute_each_poll=True,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        suggested_display_precision=0,
        icon="mdi:solar-power-variant",
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Remote Control Current Push Mode Power",
        key="remotecontrol_current_pushmode_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_remotecontrol_current_pushmode_power,
        depends_on=[],
        allow_none=True,
        recompute_each_poll=True,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        icon="mdi:solar-power-variant",
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Software Version",
        key="software_version",
        value_function=value_function_software_version_g2,
        allowedtypes=AC | HYBRID | GEN2,
        depends_on=["firmware_dsp_minor", "firmware_arm_minor"],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Software Version",
        key="software_version",
        value_function=value_function_software_version_g3,
        allowedtypes=AC | HYBRID | GEN3,
        depends_on=["firmware_dsp_minor", "firmware_arm_minor"],
        optional_depends_on=["firmware_dsp_major", "firmware_arm_major"],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Software Version",
        key="software_version",
        value_function=value_function_software_version,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        depends_on=["modbus_protocol_version"],
        depends_on_any=[("firmware_dsp", "firmware_dsp_minor"), ("firmware_arm", "firmware_arm_minor")],
        optional_depends_on=["firmware_dsp_major", "firmware_arm_major", "bootloader_version"],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g2,
        allowedtypes=AC | HYBRID | GEN2,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g3,
        allowedtypes=AC | HYBRID | GEN3,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g4,
        allowedtypes=AC | HYBRID | GEN4,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g5,
        allowedtypes=AC | HYBRID | GEN5,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g6,
        allowedtypes=AC | HYBRID | GEN6,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Battery Power Charge",
        key="battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        modbus_max=99,
        value_function=value_function_battery_power_charge,
        depends_on=["battery_1_power_charge", "battery_2_power_charge"],
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        icon="mdi:battery-charging",
    ),
    #####
    #
    # X1 Air,Boost, Mini
    #
    # X3 Mic, Mic Pro
    #
    #####
    #
    # Holding Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="RTC",
        key="rtc",
        register=0x318,
        register_data_type=REGISTER_WORDS,
        wordcount=6,
        scale=value_function_rtc,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN | GEN2 | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock",
    ),
    SolaXModbusSensorEntityDescription(
        key="export_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0x31E,
        internal=True,
        allowedtypes=MIC | GEN2 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        key="pv_limit",
        register=0x332,
        allowedtypes=MIC | GEN | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Scan Mode",
        key="mppt_scan_mode",
        register=0x34F,
        register_data_type=REGISTER_U8L,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN2 | X3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        name="Power Type",
        key="power_type",
        device_group="settings",
        register=0x34E,
        register_data_type=REGISTER_U8L,
        scale={
            1: "3 kW MIC",
            2: "4 kW MIC",
            3: "5 kW MIC",
            4: "6 kW MIC",
            5: "8 kW MIC",
            6: "10 kW MIC",
            7: "12 kW MIC",
            8: "15 kW MIC",
            9: "8 kW PRO",
            10: "10 kW PRO",
            11: "12 kW PRO EU",
            12: "12 kW PRO AU",
            13: "15 kW PRO EU",
            14: "15 kW PRO AU",
            15: "17 kW PRO EU",
            16: "17 kW PRO AU",
            17: "20 kW PRO EU",
        },
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:chip",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Output",
        key="inverter_output",
        device_group="settings",
        register=0x366,
        scale={
            0: "Stop",
            1: "Start",
        },
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:power",
    ),
    SolaXModbusSensorEntityDescription(
        name="RS485 Address",
        key="rs485_address",
        device_group="settings",
        register=0x377,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:identifier",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage Start Upper",
        key="grid_voltage_start_upper",
        device_group="settings",
        register=0x32E,
        scale=0.1,
        rounding=1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage Start Lower",
        key="grid_voltage_start_lower",
        device_group="settings",
        register=0x32F,
        scale=0.1,
        rounding=1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage Over Recover",
        key="grid_voltage_over_recover",
        device_group="settings",
        register=0x330,
        scale=0.1,
        rounding=1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage Under Recover",
        key="grid_voltage_under_recover",
        device_group="settings",
        register=0x331,
        scale=0.1,
        rounding=1,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Frequency Start Upper",
        key="grid_frequency_start_upper",
        device_group="settings",
        register=0x33A,
        scale=0.01,
        rounding=2,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Frequency Start Lower",
        key="grid_frequency_start_lower",
        device_group="settings",
        register=0x33B,
        scale=0.01,
        rounding=2,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Frequency Over Recover",
        key="grid_frequency_over_recover",
        device_group="settings",
        register=0x33C,
        scale=0.01,
        rounding=2,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Frequency Under Recover",
        key="grid_frequency_under_recover",
        device_group="settings",
        register=0x33D,
        scale=0.01,
        rounding=2,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:sine-wave",
    ),
    SolaXModbusSensorEntityDescription(
        name="Connection Gradient",
        key="connection_gradient",
        device_group="settings",
        register=0x360,
        scale=0.1,
        rounding=1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:percent",
    ),
    SolaXModbusSensorEntityDescription(
        name="Arc Option",
        key="arc_option",
        device_group="settings",
        register=0x37F,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:flash-alert",
    ),
    SolaXModbusSensorEntityDescription(
        name="Arc Software Version",
        key="arc_software_version",
        device_group="settings",
        register=0x380,
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Parallel Disconnect Off",
        key="parallel_disconnect_off",
        device_group="pm",
        register=0x37B,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3 | PM,
        icon="mdi:server-network",
    ),
    SolaXModbusSensorEntityDescription(
        name="Parallel Reconnect On",
        key="parallel_reconnect_on",
        device_group="pm",
        register=0x37C,
        scale={
            0: "Disabled",
            1: "Enabled",
        },
        entity_category=EntityCategory.DIAGNOSTIC,
        allowedtypes=MIC | GEN2 | X3 | PM,
        icon="mdi:server-network",
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_upper_1",
        device_group="settings",
        register=0x327,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_upper_2",
        device_group="settings",
        register=0x328,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_upper_3",
        device_group="settings",
        register=0x329,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_lower_1",
        device_group="settings",
        register=0x32A,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_lower_2",
        device_group="settings",
        register=0x32B,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_lower_3",
        device_group="settings",
        register=0x32C,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_10min_average",
        device_group="settings",
        register=0x32D,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_upper_1_time",
        device_group="settings",
        register=0x332,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_upper_2_time",
        device_group="settings",
        register=0x333,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_lower_1_time",
        device_group="settings",
        register=0x334,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_voltage_lower_2_time",
        device_group="settings",
        register=0x335,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_upper_1",
        device_group="settings",
        register=0x336,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_upper_2",
        device_group="settings",
        register=0x337,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_lower_1",
        device_group="settings",
        register=0x338,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_lower_2",
        device_group="settings",
        register=0x339,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_upper_1_time",
        device_group="settings",
        register=0x33E,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_upper_2_time",
        device_group="settings",
        register=0x33F,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_lower_1_time",
        device_group="settings",
        register=0x340,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="grid_frequency_lower_2_time",
        device_group="settings",
        register=0x341,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="connection_time",
        device_group="settings",
        register=0x325,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="reconnection_time",
        device_group="settings",
        register=0x326,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="soft_start_slope",
        device_group="settings",
        register=0x350,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="reconnection_gradient",
        device_group="settings",
        register=0x361,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_point",
        device_group="settings",
        register=0x342,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_ramp",
        device_group="settings",
        register=0x343,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_recover_point",
        device_group="settings",
        register=0x364,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_droop_rate",
        device_group="settings",
        register=0x36C,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_exit_delay",
        device_group="settings",
        register=0x36A,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_max_point",
        device_group="settings",
        register=0x362,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_point",
        device_group="settings",
        register=0x344,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_ramp",
        device_group="settings",
        register=0x345,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_recover_point",
        device_group="settings",
        register=0x365,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_droop_rate",
        device_group="settings",
        register=0x36D,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_exit_delay",
        device_group="settings",
        register=0x36B,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_min_point",
        device_group="settings",
        register=0x363,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_voltage_1",
        device_group="settings",
        register=0x356,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_voltage_2",
        device_group="settings",
        register=0x357,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_voltage_3",
        device_group="settings",
        register=0x358,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_voltage_4",
        device_group="settings",
        register=0x359,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_power_1",
        device_group="settings",
        register=0x35B,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_power_2",
        device_group="settings",
        register=0x35C,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_power_3",
        device_group="settings",
        register=0x35D,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_power_4",
        device_group="settings",
        register=0x35E,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pu_3tau",
        device_group="settings",
        register=0x35A,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="power_factor_setting",
        device_group="settings",
        register=0x347,
        register_data_type=REGISTER_U8H,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="fix_q_power",
        device_group="settings",
        register=0x346,
        register_data_type=REGISTER_S16,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_pf1_limit_up",
        device_group="settings",
        register=0x348,
        register_data_type=REGISTER_U8L,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_pf2_limit_down",
        device_group="settings",
        register=0x348,
        register_data_type=REGISTER_U8H,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_pf3_limit_up",
        device_group="settings",
        register=0x349,
        register_data_type=REGISTER_U8L,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_pf4_limit_down",
        device_group="settings",
        register=0x349,
        register_data_type=REGISTER_U8H,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_power_ratio_1",
        device_group="settings",
        register=0x34A,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_power_ratio_2",
        device_group="settings",
        register=0x34B,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_power_ratio_3",
        device_group="settings",
        register=0x34C,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="cos_phi_power_ratio_4",
        device_group="settings",
        register=0x34D,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_power_limit_hard",
        device_group="settings",
        register=0x372,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pgrid_control_mode",
        device_group="settings",
        register=0x3E3,
        scale={
            0: "Total",
            1: "Per Phase",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pgrid_bias_total",
        device_group="settings",
        register=0x3E5,
        register_data_type=REGISTER_U8L,
        scale={
            0: "Disable",
            1: "INV",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pgrid_bias_per_phase",
        device_group="settings",
        register=0x3E5,
        register_data_type=REGISTER_U8H,
        scale={
            0: "Disable",
            1: "INV",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pgrid_bias_power_total",
        device_group="settings",
        register=0x3E6,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pgrid_bias_power_per_phase",
        device_group="settings",
        register=0x3E7,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="general_control_value",
        device_group="settings",
        register=0x36F,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="general_control_value_hard",
        device_group="settings",
        register=0x370,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="parallel_number",
        device_group="pm",
        register=0x379,
        scale={
            0: "0",
            1: "1",
            2: "2",
            3: "3",
            4: "4",
            5: "5",
            6: "6",
        },
        allowedtypes=MIC | GEN2 | X3 | PM,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="safety_code_mic",
        device_group="settings",
        register=0x34E,
        register_data_type=REGISTER_U8H,
        scale={
            0: "VDE0126",
            1: "ARN4105",
            2: "AS4777 AU",
            3: "G98",
            4: "C10/11",
            5: "E8001",
            6: "EN50438 Netherlands",
            7: "EN50438 Denmark2019 W",
            8: "CEB",
            9: "EN5054",
            10: "NRS097 2 1",
            11: "VDE0126 Greece Island",
            12: "UTE C15 712 Fr",
            13: "IEC61727 In",
            14: "G99",
            15: "VDE0126 Greece",
            16: "France Guyana 50Hz",
            17: "France Island 50Hz",
            18: "France Island 60Hz",
            19: "AS4777 NZ",
            20: "Spain",
            21: "Chile",
            22: "EN50438 Ireland",
            23: "G98 Philippines",
            24: "Czech PPDS",
            25: "EN50438 Czech",
            26: "EN50549 1",
            27: "EN50438 Denmark2019 E",
            28: "RD1699 Island",
            29: "EN50549 Poland",
            30: "MEA Thailand",
            31: "PEA Thailand",
            32: "CEI0 21 ACEA",
            33: "AS4777 B",
            34: "AS4777 C",
            35: "User Defined",
            36: "CQC",
            37: "IEC61727 Br",
            38: "IEC61727",
            39: "IEC61727 Br LV",
            40: "TOR",
            41: "CEI0 16",
            42: "Chile 2021",
            43: "Chile 2021 MT R",
            44: "Chile 2021 MT U",
            45: "Czech 2021 2",
            46: "EN50549 Sweden",
            47: "EN50549 Romania",
            48: "Slovenia",
            49: "SSDG",
            50: "Cyprus2019",
            51: "DEWA",
            52: "EN50549 Estonia",
            53: "Lithuania",
            54: "Mexico",
            55: "Korea",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pv_connection_mode",
        device_group="settings",
        register=0x37E,
        scale={
            0: "Multi",
            1: "Comm",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="master_or_slave",
        device_group="pm",
        register=0x37A,
        scale={
            0: "Slave",
            1: "Master",
        },
        allowedtypes=MIC | GEN2 | X3 | PM,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="inverter_language",
        device_group="settings",
        register=0x37D,
        scale={
            0: "English",
            1: "German",
            2: "Polish",
            3: "French",
            4: "Portuguese",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="over_frequency_curve_type",
        device_group="settings",
        register=0x368,
        scale={
            1: "Type 1",
            2: "Type 2",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="under_frequency_curve_type",
        device_group="settings",
        register=0x369,
        scale={
            1: "Type 1",
            2: "Type 2",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_control_mode",
        device_group="settings",
        register=0x3D8,
        scale={
            0: "Disable",
            1: "Meter",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="lease_mode",
        device_group="settings",
        register=0x374,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="parallel_enable_mic",
        device_group="pm",
        register=0x378,
        allowedtypes=MIC | GEN2 | X3 | PM,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="qu_lock_enable",
        device_group="settings",
        register=0x35F,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="external_signal",
        device_group="settings",
        register=0x375,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="external_failed",
        device_group="settings",
        register=0x376,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp",
        register=0x33D,
        allowedtypes=MIC | GEN,
        blacklist=[
            "MC402T",
            "MC502T",
            "MU802T",
        ],
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm",
        register=0x33E,
        allowedtypes=MIC | GEN,
        blacklist=[
            "MC402T",
            "MC502T",
            "MU802T",
        ],
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="q-curve",
        register=0x347,
        register_data_type=REGISTER_U8L,
        scale={
            0: "Off",
            1: "Over Excited",
            2: "Under Excited",
            3: "PF(p)",
            4: "Q(u)",
            5: "FixQPower",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter ID Number",
        key="inverter_id",
        register=0x34E,
        entity_registry_enabled_default=False,
        register_data_type=REGISTER_U8L,
        allowedtypes=MIC | GEN2,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Safety code",
        key="safety_code",
        register=0x34E,
        scale={
            0: "VDE0126",
            1: "ARN4105",
            2: "AS4777_AU",
            3: "G98",
            4: "C10_11",
            5: "E8001",
            6: "EN50438_Netherlands",
            7: "EN50438_Denmark2019_W",
            8: "CEB",
            9: "CEI0_21",
            10: "NRS097_2_1",
            11: "VDE0126_Greece_Island",
            12: "UTE_C15_712_Fr",
            13: "IEC61727_In",
            14: "G99",
            15: "VDE0126_Greece",
            16: "France_Guyana_50Hz",
            17: "France_Island_50Hz",
            18: "France_Island_60Hz",
            19: "AS4777_NZ",
            20: "RD1699",
            21: "Chile",
            22: "EN50438_Ireland",
            23: "G98_Philippines",
            24: "Czech_PPDS",
            25: "EN50438_Czech",
            26: "EN50549_1",
            27: "EN50438_Denmark2019_E",
            28: "RD1699_Island",
            29: "EN50549_Poland",
            30: "MEA_Thailand",
            31: "PEA_Thailand",
            32: "CEI0_21_ACEA",
            33: "AS4777_B",
            34: "AS4777_C",
            35: "UserDefined",
            36: "CQC",
            37: "IEC61727_Br",
            38: "IEC61727",
            39: "IEC61727_Br_LV",
            40: "TOR",
            41: "CEI0_16",
            42: "Chile_2021",
            43: "Chile_2021_MT_R",
            44: "Chile_2021_MT_U",
            45: "Czech_2021_2",
            46: "EN50549_Sweden",
            47: "EN50549_Romania",
            48: "Slovenia",
        },
        entity_registry_enabled_default=False,
        register_data_type=REGISTER_U8H,
        allowedtypes=MIC | GEN2,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        key="pv_limit",
        register=0x34F,
        register_data_type=REGISTER_U8H,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="active_power_limit",
        register=0x351,
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp",
        register=0x352,
        allowedtypes=MIC | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm",
        register=0x353,
        allowedtypes=MIC | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm_boot",
        register=0x354,
        allowedtypes=MIC | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="lock_state",
        register=0x367,
        scale={
            0: "Locked",
            1: "Unlocked",
            2: "Unlocked - Advanced",
        },
        allowedtypes=MIC | GEN2 | X3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        device_group="settings",
        register=0x3C0,
        internal=True,
        allowedtypes=MIC | GEN2 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        key="lock_state",
        register=0x39A,
        scale={
            0: "Locked",
            1: "Unlocked",
            2: "Unlocked - Advanced",
        },
        allowedtypes=MIC | GEN2 | X1,
        internal=True,
        newblock=True,  # this one fails on some mics #1491 @mapotn
        ignore_readerror=True,
    ),
    #####
    #
    # Input Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 1",
        key="pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x400,
        register_type=REG_INPUT,
        ignore_readerror=True,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 2",
        key="pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x401,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 1",
        key="pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x402,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 2",
        key="pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x403,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage",
        key="inverter_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x404,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L1",
        key="inverter_voltage_l1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x404,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L2",
        key="inverter_voltage_l2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x405,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L3",
        key="inverter_voltage_l3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x406,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency",
        key="inverter_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x407,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L1",
        key="inverter_frequency_l1",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x407,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L2",
        key="inverter_frequency_l2",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x408,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L3",
        key="inverter_frequency_l3",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x409,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current",
        key="inverter_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L1",
        key="inverter_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L2",
        key="inverter_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L3",
        key="inverter_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40C,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x40D,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power",
        key="inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x40E,
        # newblock = True,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x40F,
        scale={
            0: "Waiting",
            1: "Checking",
            2: "Normal Mode",
            3: "Fault",
            4: "Permanent Fault Mode",
        },
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
        icon="mdi:run",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power L1",
        key="inverter_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x410,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power L2",
        key="inverter_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x411,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power L3",
        key="inverter_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x412,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x414,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x415,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN | GEN2 | GEN3,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x423,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.001,
        rounding=3,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x423,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN2 | GEN3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Yield",
        key="today_s_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x425,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.001,
        rounding=3,
        allowedtypes=MIC | GEN,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Yield",
        key="today_s_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x425,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | GEN3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x429,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | MPPT3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x42A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN2 | MPPT3,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x42B,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN2 | MPPT3,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power",
        key="ct_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        ignore_readerror=True,
        newblock=True,  # Do not remove, required for FW <1.38
        register=0x435,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Export",
        key="total_grid_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x437,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Import",
        key="total_grid_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x439,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Grid Export",
        key="today_s_grid_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43B,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Grid Import",
        key="today_s_grid_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43C,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power",
        key="ct_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        ignore_readerror=True,
        newblock=True,  # Do not remove, required for FW <1.38
        register=0x43B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=MIC | GEN2,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Export",
        key="total_grid_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43D,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Import",
        key="total_grid_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        allowedtypes=MIC | GEN2,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power 2",
        key="measured_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x704,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN2 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power L1",
        key="measured_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x704,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN2 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power L2",
        key="measured_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x706,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN2 | X3,
    ),
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power L3",
        key="measured_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x708,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN2 | X3,
    ),
    #####
    #
    # X1 Boost G3
    #
    # MIC Gen3
    #
    #####
    #
    # Holding Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Manufacturer",
        key="manufacturer_name",
        register=0x307,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=7,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Model Number",
        key="model_number",
        register=0x30E,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=7,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="System Power",
        key="system_on_off",
        register=0x318,
        scale={
            0: "Off",
            1: "On",
        },
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Language",
        key="language",
        register=0x319,
        scale={
            0: "English",
            1: "Deutsch",
            2: "Polskie",
            3: "Francais",
            4: "Portugues",
            5: "Espanol",
            6: "Chinese",
            7: "Italiano",
        },
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN3,
        icon="mdi:translate-variant",
    ),
    SolaXModbusSensorEntityDescription(
        key="export_device",
        scale={
            0: "Disabled",
            1: "Meter",
            2: "CT",
        },
        register=0x340,
        internal=True,
        allowedtypes=MIC | GEN3,
    ),
    SolaXModbusSensorEntityDescription(
        key="q-curve",
        register=0x347,
        register_data_type=REGISTER_U8L,
        scale={
            0: "Off",
            1: "Over Excited",
            2: "Under Excited",
            3: "PF(p)",
            4: "Q(u)",
            5: "FixQPower",
        },
        allowedtypes=MIC | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter ID Number",
        key="inverter_id",
        register=0x34E,
        entity_registry_enabled_default=False,
        register_data_type=REGISTER_U8L,
        allowedtypes=MIC | GEN3,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Safety code",
        key="safety_code",
        register=0x34E,
        scale={
            0: "VDE0126",
            1: "VDE4105",
            2: "AS 4777_2020_A",
            3: "G98/1",
            4: "C10/11",
            5: "TOR",
            6: "EN50438_NL",
            7: "Denmark2019_W",
            8: "CEB",
            9: "Cyprus2019",
            10: "cNRS097_2_1",
            11: "VDE0126_Greece",
            12: "UTE_C15_712_Fr",
            13: "IEC61727",
            14: "G99/1",
            15: "CQC",
            16: "VDE0126_Greece_is",
            17: "C15_712_Fr_island_50",
            18: "C15_712_Fr_island_60",
            19: "Guyana",
            20: "MEA_Thailand",
            21: "PEA_Thailand",
            22: "cNewZealand",
            23: "cIreland",
            24: "cCE10_21",
            25: "cRD1699",
            26: "EN50438_Sweden",
            27: "EN50549_PL",
            28: "Czech PPDS",
            29: "EN50438_Norway",
            30: "EN50438_Portug",
            31: "User-Defined",
            32: "BRAZIL",
            33: "EN50438_CEZ",
            34: "IEC_Chile",
            35: "Sri_Lanka",
            36: "BRAZIL_240",
            37: "EN50549-SK",
            38: "EN50549_EU",
            39: "G98/NI",
            40: "Denmark2019_E",
            41: "RD1699_island",
            42: "EN50549_Romania",
            43: "Philippines60Hz",
            44: "Mexico",
            45: "AS 4777_2020_B",
            46: "AS 4777_2020_C",
            47: "Chile2021 MT-U",
            48: "Chile2021 MT-R",
            49: "ACEA",
        },
        entity_registry_enabled_default=False,
        register_data_type=REGISTER_U8H,
        allowedtypes=MIC | GEN3,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        key="pv_limit",
        register=0x34F,
        register_data_type=REGISTER_U8H,
        allowedtypes=MIC | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp",
        register=0x352,
        allowedtypes=MIC | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm",
        register=0x353,
        allowedtypes=MIC | GEN3,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0x354,  # Possibly 0x33F
        internal=True,
        allowedtypes=MIC | GEN3,
    ),
    #####
    #
    # Input Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Feed-in Power",
        key="ct_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        ignore_readerror=True,
        register=0x431,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN3,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Export",
        key="total_grid_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x433,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=2,
        allowedtypes=MIC | GEN3,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Import",
        key="total_grid_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x435,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=2,
        allowedtypes=MIC | GEN3,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Solar Energy",
        key="total_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN3,
        icon="mdi:solar-power",
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Export Energy",
        key="today_s_grid_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43D,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U16,
        scale=0.1,
        rounding=2,
        allowedtypes=MIC | GEN3,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Import Energy",
        key="today_s_grid_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U16,
        scale=0.1,
        rounding=2,
        allowedtypes=MIC | GEN3,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Solar Energy",
        key="today_s_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x43F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U16,
        scale=0.1,
        rounding=2,
        allowedtypes=MIC | GEN3,
        icon="mdi:solar-power",
    ),
    #####
    #
    # X1 Boost G4
    # X1 Smart G2
    #
    # MIC Gen4
    #
    #####
    #
    # Holding Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Manufacturer",
        key="manufacturer_name",
        register=0x307,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=7,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Model Number",
        key="model_number",
        register=0x30E,
        register_data_type=REGISTER_STR,
        order32="big",
        wordcount=7,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Language",
        key="language",
        register=0x31E,
        scale={
            0: "English",
            1: "Deutsch",
            2: "Polskie",
            3: "Francais",
            4: "Portugues",
            5: "Espanol",
            6: "Chinese",
            7: "Italiano",
            8: "Nederlands",
        },
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN4,
        icon="mdi:translate-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter ID Number",
        key="inverter_id",
        register=0x31F,
        entity_registry_enabled_default=False,
        register_data_type=REGISTER_U8L,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        key="mppt_scan_mode_pv1",
        register=0x320,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="pv_limit",
        register=0x321,
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="export_power_limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0x322,
        internal=True,
        allowedtypes=MIC | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Safety code",
        key="safety_code",
        register=0x324,
        scale={
            0: "VDE0126",
            1: "VDE4105",
            2: "AS4777_A",
            3: "G98/1",
            4: "EN50549_C10_11",
            5: "TOR",
            6: "EN50438_Netherlands",
            7: "EN50438_Denmark2019_W",
            8: "CEB",
            9: "CEI0_21",
            10: "NRS097_South_Africa",
            11: "VDE0126_Greece_Island",
            12: "France_Mainland",
            13: "IEC61727_In",
            14: "G99/1",
            15: "VDE0126_Greece_Continent",
            16: "France_Guyana_50Hz",
            17: "France_Island_50Hz",
            18: "France_Island_60Hz",
            19: "AS4777_NZ",
            20: "RD1699",
            22: "EN50438_Ireland",
            23: "G98_Philippines",
            24: "EN50549_Czech_PPDS",
            25: "EN50438_Czech",
            26: "EN50549_EU",
            27: "EN50438_Denmark2019_E",
            28: "RD1699_Island",
            29: "EN50549_Poland",
            30: "MEA_Thailand",
            31: "PEA_Thailand",
            32: "CEI0_21_ACEA",
            33: "AS4777_B",
            34: "AS4777_C",
            35: "User_Defined",
            36: "CEI0_16",
            37: "IEC61727",
        },
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN4,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        key="q-curve",
        register=0x35C,
        scale={
            0: "Off",
            1: "Over Excited",
            2: "Under Excited",
            3: "PF(p)",
            4: "Q(u)",
            5: "FixQPower",
        },
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="active_power_limit",
        register=0x381,
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="mppt",
        register=0x382,
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Export Device",
        key="export_device",
        scale={
            0: "Disabled",
            1: "Meter",
            2: "CT",
        },
        register=0x384,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:meter-electric",
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_arm",
        register=0x390,
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="firmware_dsp",
        register=0x394,
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="lock_state",
        register=0x39A,
        scale={
            0: "Locked",
            1: "Unlocked",
            2: "Unlocked - Advanced",
        },
        allowedtypes=MIC | GEN4,
        internal=True,
        ignore_readerror=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="System Power",
        key="system_on_off",
        register=0x39B,
        scale={
            0: "Off",
            1: "On",
        },
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        key="mppt_scan_mode_pv2",
        register=0x3A6,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN4,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="mppt_scan_mode_pv3",
        register=0x3A7,
        scale={
            0: "Off",
            1: "Low",
            2: "Middle",
            3: "High",
        },
        allowedtypes=MIC | GEN4 | MPPT3,
        internal=True,
    ),
    #####
    #
    # Input Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage",
        key="inverter_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x400,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN4 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current",
        key="inverter_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x403,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency",
        key="inverter_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x406,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        sleepmode=SLEEPMODE_LASTAWAKE,
        allowedtypes=MIC | GEN4 | X1,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power",  # Grid connection meter
        key="ct_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x408,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=MIC | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power",  # Inverter AC connection
        key="inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x409,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 1",
        key="pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x40A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 2",
        key="pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x40B,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x40C,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4 | MPPT3,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 1",
        key="pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40D,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 2",
        key="pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40E,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x40F,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4 | MPPT3,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x410,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x411,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x412,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x413,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Control Board Temperature",
        key="control_board_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x414,
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x415,
        scale={
            0: "Waiting",
            1: "Checking",
            2: "Normal Mode",
            3: "Fault",
            4: "Permanent Fault Mode",
            5: "Update Mode",
            6: "EPS Checking",
            7: "EPS Mode",
        },
        register_type=REG_INPUT,
        allowedtypes=MIC | GEN4,
        icon="mdi:run",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x42B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN4,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Mode Runtime",
        key="grid_mode_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        entity_registry_enabled_default=False,
        register=0x42D,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4,
        icon="mdi:timer",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Export",
        key="total_grid_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x42F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN4,
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Grid Import",
        key="total_grid_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x431,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        allowedtypes=MIC | GEN4,
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Yield",
        key="today_s_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x437,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=MIC | GEN4,
    ),
    #####
    #
    # X3 MAX MEGA G1
    #
    #
    #####
    #
    # Holding Registers
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L1",
        key="inverter_voltage_l1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x1001,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L1",
        key="inverter_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x1002,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power L1",
        key="measured_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1003,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L1",
        key="inverter_frequency_l1",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1005,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L2",
        key="inverter_voltage_l2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x1006,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L2",
        key="inverter_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x1007,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power L2",
        key="measured_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1008,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L2",
        key="inverter_frequency_l2",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x100A,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage L3",
        key="inverter_voltage_l3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x100B,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current L3",
        key="inverter_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x100C,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power L3",
        key="measured_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x100D,
        register_data_type=REGISTER_U32,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency L3",
        key="inverter_frequency_l3",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x100F,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 1",
        key="pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x1010,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 1",
        key="pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x1011,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1012,
        allowedtypes=MAX,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 2",
        key="pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x1014,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 2",
        key="pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x1015,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1016,
        allowedtypes=MAX,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x1018,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x1019,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x101A,
        allowedtypes=MAX,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x101C,
        allowedtypes=MAX,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x101D,
        scale={
            0: "Initial Mode",
            1: "Standby Mode",
            3: "Normal Mode",
            5: "Fault Mode",
            9: "Shutdown mode",
        },
        allowedtypes=MAX,
        icon="mdi:run",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 4",
        key="pv_voltage_4",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x103E,
        scale=0.1,
        rounding=1,
        allowedtypes=MAX,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 4",
        key="pv_current_4",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x103F,
        scale=0.01,
        rounding=2,
        allowedtypes=MAX,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 4",
        key="pv_power_4",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x1040,
        allowedtypes=MAX,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Model Number",
        key="model_number",
        register=0x1A00,
        register_data_type=REGISTER_STR,
        wordcount=8,
        allowedtypes=MAX,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Serial Number",
        key="serial_number",
        register=0x1A10,
        register_data_type=REGISTER_STR,
        wordcount=8,
        allowedtypes=MAX,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Software Version",
        key="software_version",
        register=0x1A1C,
        register_data_type=REGISTER_STR,
        wordcount=3,
        allowedtypes=MAX,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Qty",
        key="mppt_qty",
        register=0x1A3B,
        allowedtypes=MAX,
        icon="mdi:information",
    ),
    #####
    #
    # Computed
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Grid Feed-in Power",
        key="measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_measured_power,
        external_override="external_measured_power",
        allowedtypes=MIC,
        depends_on=["ct_power"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export",
        key="grid_export",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_grid_export,
        allowedtypes=MIC,
        depends_on=["measured_power"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Import",
        key="grid_import",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_grid_import,
        allowedtypes=MIC,
        depends_on=["measured_power"],
        icon="mdi:home-import-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="House Load",
        key="house_load",
        value_function=value_function_house_load,
        depends_on=["inverter_power", "measured_power"],
        external_override="external_house_load",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MIC,
        icon="mdi:home-lightning-bolt",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        value_function=value_function_pv_power_total,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MIC,
        depends_on=[f"pv_power_{index}" for index in range(1, 11)],
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Software Version",
        key="software_version",
        value_function=value_function_software_version_mic,
        allowedtypes=MIC,
        depends_on=["firmware_dsp", "firmware_arm"],
        optional_depends_on=["firmware_arm_boot"],
        blacklist=[
            "MU802T",
        ],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g1,
        allowedtypes=MIC | GEN,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g2,
        allowedtypes=MIC | GEN2,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g3,
        allowedtypes=MIC | GEN3,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Hardware Version",
        key="hardware_version",
        value_function=value_function_hardware_version_g4,
        allowedtypes=MIC | GEN4,
        depends_on=[],
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
]

TIME_TYPES = [
    SolaXModbusTimeEntityDescription(
        name="Force Charge P1 Start",
        key="charge_start_1",
        register=0x26,
        option_dict=TIME_OPTIONS,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P1 Stop",
        key="charge_end_1",
        register=0x27,
        option_dict=TIME_OPTIONS,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P2 Start",
        key="charge_start_2",
        register=0x2A,
        option_dict=TIME_OPTIONS,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P2 Stop",
        key="charge_end_2",
        register=0x2B,
        option_dict=TIME_OPTIONS,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Backup Charge Start",
        key="backup_charge_start",
        register=0x95,  # Hours register (minutes will be written to 0x96)
        option_dict=TIME_OPTIONS_SEPARATE_REGISTERS,
        wordcount=2,
        write_method=WRITE_SINGLE_MODBUS,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Backup Charge Stop",
        key="backup_charge_end",
        register=0x97,  # Hours register (minutes will be written to 0x96)
        option_dict=TIME_OPTIONS_SEPARATE_REGISTERS,
        wordcount=2,
        write_method=WRITE_SINGLE_MODBUS,
        allowedtypes=AC | HYBRID | GEN2 | GEN3,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P1 Start",
        key="discharge_start_1",
        register=0x28,
        option_dict=TIME_OPTIONS,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P1 Stop",
        key="discharge_end_1",
        register=0x29,
        option_dict=TIME_OPTIONS,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P2 Start",
        key="discharge_start_2",
        register=0x2C,
        option_dict=TIME_OPTIONS,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P2 Stop",
        key="discharge_end_2",
        register=0x2D,
        option_dict=TIME_OPTIONS,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P1 Stop",
        key="charge_end_1",
        register=0x69,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P2 Stop",
        key="charge_end_2",
        register=0x6E,
        active_when={"charge_and_discharge_period2_enable": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P1 Start",
        key="charge_start_1",
        register=0x68,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Force Charge P2 Start",
        key="charge_start_2",
        register=0x6D,
        active_when={"charge_and_discharge_period2_enable": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P1 Stop",
        key="discharge_end_1",
        register=0x6B,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P2 Stop",
        key="discharge_end_2",
        register=0x70,
        active_when={"charge_and_discharge_period2_enable": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P1 Start",
        key="discharge_start_1",
        register=0x6A,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allowed Discharge P2 Start",
        key="discharge_start_2",
        register=0x6F,
        active_when={"charge_and_discharge_period2_enable": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Battery Heating P1 Start",
        key="battery_heating_start_time_1",
        register=0xD0,
        active_when={"battery_heating": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Battery Heating P1 Stop",
        key="battery_heating_end_time_1",
        register=0xD1,
        active_when={"battery_heating": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Battery Heating P2 Start",
        key="battery_heating_start_time_2",
        register=0xD2,
        active_when={"battery_heating": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Battery Heating P2 Stop",
        key="battery_heating_end_time_2",
        register=0xD3,
        active_when={"battery_heating": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allow Work Start",
        key="generator_start_time_1",
        register=0xE8,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Allow Work Stop",
        key="generator_stop_time_1",
        register=0xE9,
        device_group="external_generator",
        active_when={"generator_control": ("Dry Contact",)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Peak Shaving Discharge P1 Start",
        key="peakshaving_discharge_start_time_1",
        register=0xEA,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Peak Shaving Discharge P1 Stop",
        key="peakshaving_discharge_stop_time_1",
        register=0xEB,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Peak Shaving Discharge P2 Start",
        key="peakshaving_discharge_start_time_2",
        register=0xEC,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Peak Shaving Discharge P2 Stop",
        key="peakshaving_discharge_stop_time_2",
        register=0xED,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=HYBRID | GEN4 | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P1 Start",
        key="generator_charge_start_time_1",
        register=0x100,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P1 Stop",
        key="generator_charge_stop_time_1",
        register=0x101,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P1 Start",
        key="generator_discharge_start_time_1",
        register=0x102,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P1 Stop",
        key="generator_discharge_stop_time_1",
        register=0x103,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P2 Start",
        key="generator_charge_start_time_2",
        register=0x105,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P2 Stop",
        key="generator_charge_stop_time_2",
        register=0x106,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P2 Start",
        key="generator_discharge_start_time_2",
        register=0x107,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P2 Stop",
        key="generator_discharge_stop_time_2",
        register=0x108,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P1 Start",
        key="generator_charge_start_time_1",
        register=0x103,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P1 Stop",
        key="generator_charge_stop_time_1",
        register=0x104,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P1 Start",
        key="generator_discharge_start_time_1",
        register=0x105,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P1 Stop",
        key="generator_discharge_stop_time_1",
        register=0x106,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact")},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P2 Start",
        key="generator_charge_start_time_2",
        register=0x108,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P2 Stop",
        key="generator_charge_stop_time_2",
        register=0x109,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P2 Start",
        key="generator_discharge_start_time_2",
        register=0x10A,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P2 Stop",
        key="generator_discharge_stop_time_2",
        register=0x10B,
        device_group="external_generator",
        active_when={"generator_control": ("ATS Control", "Dry Contact"), "generator_time_2": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN5 | GEN6,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusTimeEntityDescription(
        name="Work Time P1 Stop",
        key="work_end_time_1",
        register=0xBF,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",), "schedule": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-clock",
    ),
    SolaXModbusTimeEntityDescription(
        name="Work Time P2 Stop",
        key="work_end_time_2",
        register=0xC1,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",), "schedule": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-clock",
    ),
    SolaXModbusTimeEntityDescription(
        name="Work Time P1 Start",
        key="work_start_time_1",
        register=0xBE,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",), "schedule": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-clock",
    ),
    SolaXModbusTimeEntityDescription(
        name="Work Time P2 Start",
        key="work_start_time_2",
        register=0xC0,
        device_group="dry_contact",
        active_when={"dry_contact_mode": ("Load Management",), "work_mode": ("Smart Save",), "schedule": (1,)},
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN4,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-clock",
    ),
]

# ============================ plugin declaration =================================================


@dataclass(kw_only=True)
class solax_plugin(plugin_base):
    def isAwake(self, datadict: dict[str, Any]) -> bool:
        """determine if inverter is awake based on polled datadict"""
        return datadict.get("run_mode", None) == "Normal Mode"

    def wakeupButton(self) -> str:
        """in order to wake up  the inverter , press this button"""
        return "battery_awaken"

    async def async_determineInverterType(self, hub: Any, configdict: dict[str, Any]) -> int:
        # global SENSOR_TYPES
        _LOGGER.info("%s: trying to determine inverter type", hub.name)
        self.inverter_model = None
        seriesnumber = await async_read_serialnr(hub, 0x0)
        if not seriesnumber:
            seriesnumber = await async_read_serialnr(hub, 0x300)  # bug in Endian.LITTLE decoding?
        if not seriesnumber:
            seriesnumber = await async_read_serialnr(hub, 0x1A10)
        if not seriesnumber:
            _LOGGER.error("%s: cannot find any serial number(s)", hub.name)
            seriesnumber = "unknown"

        # derive invertertupe from seriiesnumber
        if seriesnumber.startswith("L30"):
            invertertype = HYBRID | GEN2 | X1  # Gen2 X1 SK-TL 3kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[1:2]}.{seriesnumber[2:3]}kW SK-TL"
        elif seriesnumber.startswith("U30"):
            invertertype = HYBRID | GEN2 | X1  # Gen2 X1 SK-SU 3kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[1:2]}.{seriesnumber[2:3]}kW SK-SU"
        elif seriesnumber.startswith("L37"):
            invertertype = HYBRID | GEN2 | X1  # Gen2 X1 SK-TL 3.7kW Untested
            self.inverter_model = f"X1-Hybrid-{seriesnumber[1:2]}.{seriesnumber[2:3]}kW SK-TL"
        elif seriesnumber.startswith("U37"):
            invertertype = HYBRID | GEN2 | X1  # Gen2 X1 SK-SU 3.7kW Untested
            self.inverter_model = f"X1-Hybrid-{seriesnumber[1:2]}.{seriesnumber[2:3]}kW SK-SU"
        elif seriesnumber.startswith("L50"):
            invertertype = HYBRID | GEN2 | X1  # Gen2 X1 SK-TL 5kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[1:2]}.{seriesnumber[2:3]}kW SK-TL"
        elif seriesnumber.startswith("U50"):
            invertertype = HYBRID | GEN2 | X1  # Gen2 X1 SK-SU 5kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[1:2]}.{seriesnumber[2:3]}kW SK-SU"
        elif seriesnumber.startswith("H1E"):
            invertertype = HYBRID | GEN3 | X1  # Gen3 X1 Early
            self.inverter_model = f"X1-Hybrid-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("H1I"):
            invertertype = HYBRID | GEN3 | X1  # Gen3 X1 Alternative
            self.inverter_model = f"X1-Hybrid-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("HCC"):
            invertertype = HYBRID | GEN3 | X1  # Gen3 X1 Alternative
            self.inverter_model = f"X1-Hybrid-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("HUE"):
            invertertype = HYBRID | GEN3 | X1  # Gen3 X1 Late
            self.inverter_model = f"X1-Hybrid-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("XRE"):
            invertertype = HYBRID | GEN3 | X1  # Gen3 X1 Alternative
            self.inverter_model = f"X1-Hybrid-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("XAC"):
            invertertype = AC | GEN3 | X1  # X1AC
            self.inverter_model = "X1-AC"
        elif seriesnumber.startswith("PRI"):
            invertertype = FIT | GEN3 | X1  # X1-FIT GEN3: AC hardware, uses Hybrid register layout for some registers
            self.inverter_model = "X1-FIT"
        elif seriesnumber.startswith("H3DE"):
            invertertype = HYBRID | GEN3 | X3  # Gen3 X3
            self.inverter_model = f"X3-Hybrid-{seriesnumber[3:5]}kW"
        elif seriesnumber.startswith("H3E"):
            invertertype = HYBRID | GEN3 | X3  # Gen3 X3
            self.inverter_model = f"X3-Hybrid-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("H3LE"):
            invertertype = HYBRID | GEN3 | X3  # Gen3 X3
            self.inverter_model = f"X3-Hybrid-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("H3PE"):
            invertertype = HYBRID | GEN3 | X3  # Gen3 X3
            self.inverter_model = f"X3-Hybrid-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("H3UE"):
            invertertype = HYBRID | GEN3 | X3  # Gen3 X3
            self.inverter_model = f"X3-Hybrid-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("F3D"):
            invertertype = AC | GEN3 | X3  # RetroFit
            self.inverter_model = "X3-RetroFit"
        elif seriesnumber.startswith("F3E"):
            invertertype = AC | GEN3 | X3  # RetroFit
            self.inverter_model = "X3-RetroFit"
        elif seriesnumber.startswith("63130"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 3.0kW (TIGO TSI 3kW)
            self.inverter_model = f"X1-TIGO-TSI-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("63150"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 5.0kW
            self.inverter_model = f"X1-TIGO-TSI-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("63160"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 6.0kW (TIGO TSI-6K1D)
            self.inverter_model = f"X1-TIGO-TSI-{seriesnumber[3:4]}.{seriesnumber[4:5]}kW"
        elif seriesnumber.startswith("H43"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 3kW / 3.7kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H44"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 alt 5kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H450"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 5.0kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H460"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 6kW?
            self.inverter_model = f"X1-Hybrid-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H475"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 X1 7.5kW
            self.inverter_model = f"X1-Hybrid-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("F43"):
            invertertype = AC | GEN4 | X1  # RetroFit X1 3kW / 3.7kW?
            self.inverter_model = f"X1-RetroFit-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("F450"):
            invertertype = AC | GEN4 | X1  # RetroFit 5kW
            self.inverter_model = f"X1-RetroFit-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("F460"):
            invertertype = AC | GEN4 | X1  # RetroFit X1 6kW?
            self.inverter_model = f"X1-RetroFit-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("F475"):
            invertertype = AC | GEN4 | X1  # RetroFit X1 7.5kW?
            self.inverter_model = f"X1-RetroFit-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("PRE"):
            invertertype = AC | GEN4 | X1  # RetroFit
            self.inverter_model = "X1-RetroFit"
        elif seriesnumber.startswith("H53"):
            invertertype = HYBRID | GEN5 | X1  # X1-IES 3.7kW?
            self.inverter_model = f"X1-IES-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H55"):
            invertertype = HYBRID | GEN5 | X1 | MPPT3  # X1-IES 5kW?
            self.inverter_model = f"X1-IES-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H56"):
            invertertype = HYBRID | GEN5 | X1 | MPPT3  # X1-IES 6kW?
            self.inverter_model = f"X1-IES-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("H58"):
            invertertype = HYBRID | GEN5 | X1 | MPPT3  # X1-IES 8kW
            self.inverter_model = f"X1-IES-{seriesnumber[2:3]}.{seriesnumber[3:4]}kW"
        elif seriesnumber.startswith("10M"):
            kw_value = int(seriesnumber[3:5], 16)
            invertertype = HYBRID | GEN6 | X1
            if kw_value < 8:
                invertertype |= MPPT3
            else:
                invertertype |= MPPT4
            self.inverter_model = f"X1-VAST-{kw_value}kW"  # datasheet name X1-VAST-6K
        elif seriesnumber.startswith("63110"):
            invertertype = HYBRID | GEN4 | X3  # TIGO TSI X3
            self.inverter_model = "X3-TIGO TSI"
        elif seriesnumber.startswith("H31"):
            invertertype = HYBRID | GEN4 | X3  # TIGO TSI X3
            self.inverter_model = "X3-TIGO TSI"
        elif seriesnumber.startswith(("H34", "N34")):
            invertertype = HYBRID | GEN4 | X3  # Gen4 X3 5-15kW
            self.inverter_model = f"X3-Hybrid-{int(seriesnumber[4:6])}kW"
        elif seriesnumber.startswith("H3VC83"):
            invertertype = HYBRID | GEN4 | X1  # Gen4 8.3kW
            self.inverter_model = f"X3-Hybrid-{seriesnumber[4:5]}.{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("F34"):
            invertertype = AC | GEN4 | X3  # Gen4 X3 FIT
            self.inverter_model = "X3-RetroFit"
        elif seriesnumber.startswith("H35A0"):
            invertertype = HYBRID | GEN5 | X3  # X3-IES 4-8kW A
            self.inverter_model = f"X3-IES-{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("H35A1"):
            invertertype = HYBRID | GEN5 | X3  # X3-IES 10-15kW A
            self.inverter_model = f"X3-IES-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("P35A0"):
            invertertype = HYBRID | GEN5 | X3  # X3-IES 4-8kW P
            self.inverter_model = f"X3-IES-{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("P35A1"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3-IES 10-15kW P
            self.inverter_model = f"X3-IES-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("H35F0"):
            invertertype = HYBRID | GEN5 | X3  # X3-IES 4-8kW F
            self.inverter_model = f"X3-IES-{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("H35F1"):
            invertertype = HYBRID | GEN5 | X3  # X3-IES 10-15kW F
            self.inverter_model = f"X3-IES-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith("P35G1"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3-IES-P 10-15kW G
            self.inverter_model = f"X3-IES-{seriesnumber[4:6]}kW"
        elif seriesnumber.startswith(("H3BC15L", "H3BC15M")):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 15KP C #1668
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BC15"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra C
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BC19"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra C
            self.inverter_model = "X3-Ultra-19.9kW"
        elif seriesnumber.startswith("H3BC20L"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP C
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BC20K"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP C #1668
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BC20"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra C
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BC25"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra C
            self.inverter_model = "X3-Ultra-25kW"
        elif seriesnumber.startswith("H3BC30"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra C
            self.inverter_model = "X3-Ultra-30kW"
        elif seriesnumber.startswith("H3BD15L"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 15KP D #1668
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BD15"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra D
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BD19"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra D
            self.inverter_model = "X3-Ultra-19.9kW"
        elif seriesnumber.startswith("H3BD20L"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP D
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BD20K"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP D #1668
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BD20"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra D
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BD25"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra D
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BD30"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra D
            self.inverter_model = "X3-Ultra-30kW"
        elif seriesnumber.startswith(("H3BF15L", "H3BF15K")):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 15KP F #1668
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BF15"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra F
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BF19"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra F
            self.inverter_model = "X3-Ultra-19.9kW"
        elif seriesnumber.startswith("H3BF20L"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP F
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BF20K"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP F #1668
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BF20"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra F
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BF25"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra F
            self.inverter_model = "X3-Ultra-25kW"
        elif seriesnumber.startswith("H3BF30"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra F
            self.inverter_model = "X3-Ultra-30kW"
        elif seriesnumber.startswith("H3BG15L"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 15KP G #1668
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BG15"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra G
            self.inverter_model = "X3-Ultra-15kW"
        elif seriesnumber.startswith("H3BG19"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra G
            self.inverter_model = "X3-Ultra-19.9kW"
        elif seriesnumber.startswith("H3BG20L"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP G
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BG20K"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra 20KP G #1668
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BG20"):
            invertertype = HYBRID | GEN5 | X3  # X3 Ultra G
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BG25"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra G
            self.inverter_model = "X3-Ultra-20kW"
        elif seriesnumber.startswith("H3BG30"):
            invertertype = HYBRID | GEN5 | MPPT3 | X3  # X3 Ultra G
            self.inverter_model = "X3-Ultra-30kW"
        elif seriesnumber.startswith("10K"):
            kw_value = int(seriesnumber[3:5], 16)
            invertertype = HYBRID | GEN6 | X3  # X3-HYB-G4 PRO
            if kw_value >= 8:
                invertertype |= MPPT3
            self.inverter_model = f"X3-G4PRO-{kw_value}kW"  # datasheet name X3-HYB-4.0-P
        elif seriesnumber.startswith("8021"):
            invertertype = HYBRID | GEN5 | MPPT5 | X3  # X3-Aelio #1555, Contains 5 or 6 MPPT depending on size
            self.inverter_model = "X3-Aelio"
        elif seriesnumber.startswith("XAU"):
            invertertype = MIC | GEN2 | X1  # X1-Boost
            self.inverter_model = "X1-Boost"
        elif seriesnumber.startswith("XB3"):
            invertertype = MIC | GEN3 | X1  # X1-Boost G3
            self.inverter_model = "X1-Boost"
        elif seriesnumber.startswith("XBE"):
            invertertype = MIC | GEN2 | X1  # X1-Boost
            self.inverter_model = "X1-Boost"
        elif seriesnumber.startswith("XBU"):
            invertertype = MIC | GEN3 | X1  # X1-Boost G3 #2351
            self.inverter_model = "X1-Boost"
        elif seriesnumber.startswith("XAT"):
            invertertype = MIC | GEN3 | X1  # X1-Mini G3 #1340
            self.inverter_model = "X1-Mini"
        elif seriesnumber.startswith("XM2"):
            invertertype = MIC | GEN3 | X1  # X1-Mini G3 #2153
            self.inverter_model = "X1-Mini"
        elif seriesnumber.startswith("XM3"):
            invertertype = MIC | GEN3 | X1  # X1-Mini G3
            self.inverter_model = "X1-Mini"
        elif seriesnumber.startswith("XB4"):
            invertertype = MIC | GEN4 | X1  # X1-Boost G4
            self.inverter_model = "X1-Boost"
        elif seriesnumber.startswith("XM4"):
            invertertype = MIC | GEN4 | X1  # X1-Mini G4
            self.inverter_model = "X1-Mini"
        elif seriesnumber.startswith("XMA"):
            invertertype = MIC | GEN3 | X1  # X1-Mini G3
            self.inverter_model = "X1-Mini"
        elif seriesnumber.startswith("ZA4"):
            invertertype = MIC | GEN4 | X1  # X1-Boost G4
            self.inverter_model = "X1-Boost"
        elif seriesnumber.startswith("XST"):
            invertertype = MIC | GEN4 | X1 | MPPT3  # X1-SMART-G2 (Gen4 Registers)
            self.inverter_model = "X1-SMART-G2"
        elif seriesnumber.startswith("MC103T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MP153T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC402T"):
            invertertype = MIC | GEN | X3  # MIC X3 #1339
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC502T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU502T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC602T"):
            invertertype = MIC | GEN | X3  # MIC X3 6kW
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU602T"):
            invertertype = MIC | GEN | X3  # MIC X3 6kW
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC702T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU702T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC802T"):
            invertertype = MIC | GEN | X3  # MIC X3 8kW
        elif seriesnumber.startswith("MCU08T"):
            invertertype = MIC | GEN | X3  # MIC X3 8kW
        elif seriesnumber.startswith("MU802T"):
            invertertype = MIC | GEN | X3  # MIC X3
        elif seriesnumber.startswith("MC803T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU803T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU902T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU103T"):
            invertertype = MIC | GEN | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC806T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MU806T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC106T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC203T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC204T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC205T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC206T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC208T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC210T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC212T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MC215T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("MP156T"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC"
        elif seriesnumber.startswith("PU"):
            invertertype = MIC | GEN2 | X3  # MIC X3
            self.inverter_model = "X3-MIC Pro"
        elif seriesnumber.startswith("MPT"):
            kw_value = int(seriesnumber[3:5])
            invertertype = MIC | GEN2 | X3
            if kw_value >= 25:
                invertertype |= MPPT3
            self.inverter_model = f"X3-MIC PRO-{kw_value}kW"  # datasheet name X3-MIC-3K-G2
        elif seriesnumber.startswith("MAX"):
            invertertype = MAX  # MAX G1
            self.inverter_model = "X3-MAX"
        else:
            invertertype = 0
            _LOGGER.error("unrecognized inverter type - serial number: %s", seriesnumber)

        hub.inverter_model = self.inverter_model if invertertype > 0 else None
        hub._has_local_inverter_model = True

        if invertertype > 0:
            # Firmware metadata is needed before the first poll so the device registry and
            # protocol-specific register filters start with the right values.
            if invertertype & (GEN4 | GEN5 | GEN6):
                await async_read_inverter_firmware_info(hub)
                if invertertype & GEN4:
                    hub.data["hardware_version"] = value_function_hardware_version_g4(0, None, hub.data)
                elif invertertype & GEN5:
                    hub.data["hardware_version"] = value_function_hardware_version_g5(0, None, hub.data)
                elif invertertype & GEN6:
                    hub.data["hardware_version"] = value_function_hardware_version_g6(0, None, hub.data)
                if "firmware_dsp" in hub.data or "firmware_dsp_minor" in hub.data:
                    hub.data["software_version"] = value_function_software_version(0, None, hub.data)

            read_eps = configdict.get(CONF_READ_EPS, DEFAULT_READ_EPS)
            read_pm = configdict.get(CONF_READ_PM, DEFAULT_READ_PM)
            if read_eps:
                invertertype = invertertype | EPS
            if read_pm:
                invertertype = invertertype | PM

        return invertertype

    def matchInverterWithMask(
        self, inverterspec: int, entitymask: int, serialnumber: str = "not relevant", blacklist: list[str] | None = None
    ) -> bool:
        # returns true if the entity needs to be created for an inverter
        genmatch = ((inverterspec & entitymask & ALL_GEN_GROUP) != 0) or (entitymask & ALL_GEN_GROUP == 0)
        xmatch = ((inverterspec & entitymask & ALL_X_GROUP) != 0) or (entitymask & ALL_X_GROUP == 0)
        hybmatch = ((inverterspec & entitymask & ALL_TYPE_GROUP) != 0) or (entitymask & ALL_TYPE_GROUP == 0)
        epsmatch = ((inverterspec & entitymask & ALL_EPS_GROUP) != 0) or (entitymask & ALL_EPS_GROUP == 0)
        dcbmatch = ((inverterspec & entitymask & ALL_DCB_GROUP) != 0) or (entitymask & ALL_DCB_GROUP == 0)
        mpptmatch = ((inverterspec & entitymask & ALL_MPPT_GROUP) != 0) or (entitymask & ALL_MPPT_GROUP == 0)
        pmmatch = ((inverterspec & entitymask & ALL_PM_GROUP) != 0) or (entitymask & ALL_PM_GROUP == 0)
        blacklisted = False
        if blacklist:
            for start in blacklist:
                if serialnumber.startswith(start):
                    blacklisted = True
        return (genmatch and xmatch and hybmatch and epsmatch and dcbmatch and mpptmatch and pmmatch) and not blacklisted

    def getSoftwareVersion(self, new_data: dict[str, Any]) -> str | None:
        return new_data.get("software_version", None)

    def getHardwareVersion(self, new_data: dict[str, Any]) -> str | None:
        return new_data.get("hardware_version", None)

    def localDataCallback(self, hub: Any) -> bool:
        # adapt the read scales for export_control_user_limit if exception is configured
        # only called after initial polling cycle and subsequent modifications to local data
        _LOGGER.info("local data update callback")

        config_scale_entity = hub.numberEntities.get("config_export_control_limit_readscale")
        if config_scale_entity and config_scale_entity.enabled:
            new_read_scale = hub.data.get("config_export_control_limit_readscale")
            if new_read_scale is not None:
                _LOGGER.info("local data update callback for read_scale: %s enabled: %s", new_read_scale, config_scale_entity.enabled)
                number_entity = hub.numberEntities.get("export_control_user_limit")
                sensor_entity = hub.sensorEntities.get("export_control_user_limit")
                if number_entity:
                    number_entity.entity_description = replace(
                        number_entity.entity_description,
                        read_scale=new_read_scale,
                    )
                if sensor_entity:
                    sensor_entity.entity_description = replace(
                        sensor_entity.entity_description,
                        read_scale=new_read_scale,
                    )

        # For parallel mode Master inverters, use inverter_power_kw for active-power limits.
        # This allows proper ±limits for multi-inverter systems (e.g., 3× 15kW = ±45kW)
        parallel_setting = hub.data.get("parallel_setting", "Free")
        if parallel_setting == "Master":
            # Use inverter_power_kw (total system capacity) for active-power limits.
            # The direct mode 2/3 charge/discharge power gets the same limits, so its
            # per-inverter rated limit (MAX_EXPORT) does not cap a parallel system.
            system_limit_w = hub.inverterPowerKw * 1000  # Convert kW to W
            hub.data["remotecontrol_pm_inverter_limit"] = system_limit_w
            for key in ("remotecontrol_active_power", "remotecontrol_charge_discharge_power_direct"):
                number_entity = hub.numberEntities.get(key)
                if number_entity:
                    number_entity._attr_native_min_value = -system_limit_w
                    number_entity._attr_native_max_value = system_limit_w
                    number_entity.entity_description = replace(
                        number_entity.entity_description,
                        native_min_value=-system_limit_w,
                        native_max_value=system_limit_w,
                    )
                    _LOGGER.info("Parallel Master: Set %s limits to ±%sW (inverter_power_kw=%skW)", key, system_limit_w, hub.inverterPowerKw)

        # For single inverters or if config_max_export is enabled, use config_max_export.
        # Parallel Master active-power limits are handled above using total system power,
        # but export_control_user_limit still needs the configured max export range.
        config_maxexport_entity = hub.numberEntities.get("config_max_export")
        if config_maxexport_entity and config_maxexport_entity.enabled:
            new_max_export = hub.data.get("config_max_export")
            if new_max_export is not None:
                for key in [
                    "remotecontrol_active_power",
                    "export_control_user_limit",
                    "generator_max_charge",
                ]:
                    number_entity = hub.numberEntities.get(key)
                    if not number_entity:
                        continue
                    if parallel_setting == "Master" and key == "remotecontrol_active_power":
                        continue
                    number_entity._attr_native_max_value = new_max_export
                    # update description also, not sure whether needed or not
                    number_entity.entity_description = replace(
                        number_entity.entity_description,
                        native_max_value=new_max_export,
                    )
                    _LOGGER.info("local data update callback for entity: %s new limit: %s", key, new_max_export)

        return False


# Energy Dashboard Virtual Device mapping
# Details: docs/solax/ENERGY_DASHBOARD_MAPPING_GEN1_GEN6.md
from .energy_dashboard import EnergyDashboardMapping, EnergyDashboardSensorMapping  # noqa: E402

ENERGY_DASHBOARD_MAPPING = EnergyDashboardMapping(
    plugin_name="solax",
    inverter_count_key="pm_inverter_count",
    mappings=[
        # ===== SOC SENSOR =====
        # Battery SoC %
        EnergyDashboardSensorMapping(
            source_key="battery_capacity",
            target_key="battery_soc",
            name="Battery SoC",
            allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # ===== POWER SENSORS =====
        # Grid Power
        EnergyDashboardSensorMapping(
            source_key="measured_power",
            target_key="grid_power",
            name="Grid Power",
            invert=True,
            icon="mdi:transmission-tower",
            skip_pm_individuals=True,
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Solar Power
        EnergyDashboardSensorMapping(
            source_key="pv_power_total",
            source_key_pm="pm_total_pv_power",
            target_key="solar_power",
            name="Solar Power",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # PV Variant Power (per string)
        EnergyDashboardSensorMapping(
            source_key="pv_power_{n}",
            target_key="pv_power_{n}",
            name="PV Power {n}",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Battery Power (GEN2-6 only)
        EnergyDashboardSensorMapping(
            source_key="battery_power_charge",
            source_key_pm="pm_battery_power_charge",
            target_key="battery_power",
            name="Battery Power",
            invert=True,
            allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Home Consumption Power
        EnergyDashboardSensorMapping(
            source_key="house_load",
            source_key_pm="pm_total_house_load",
            target_key="home_consumption_power",
            name="Home Consumption Power",
            skip_pm_individuals=True,
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Grid to Battery Power (derived from inverter power)
        EnergyDashboardSensorMapping(
            source_key="inverter_power",
            target_key="grid_to_battery_power",
            name="Grid to Battery Power",
            filter_function=lambda v: max(0 - v, 0),
            icon="mdi:transmission-tower-export",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # ===== ENERGY SENSORS =====
        # PV Variant Energy (per string, Riemann sum)
        EnergyDashboardSensorMapping(
            source_key="pv_power_{n}",
            target_key="pv_energy_{n}",
            name="PV Energy {n}",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Grid Import Energy (Riemann sum)
        # We use integral as the measured power sensor may be overridden
        # by an external source on devices with no working CT.
        EnergyDashboardSensorMapping(
            source_key="measured_power",
            target_key="grid_energy_import",
            name="Grid Import Energy",
            use_riemann_sum=True,
            filter_function=lambda v: abs(min(0, v)),
            allowedtypes=AC | HYBRID | MIC,
        ),
        # Grid Export Energy (Riemann sum)
        # We use integral as the measured power sensor may be overridden
        # by an external source on devices with no working CT.
        EnergyDashboardSensorMapping(
            source_key="measured_power",
            target_key="grid_energy_export",
            name="Grid Export Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            allowedtypes=AC | HYBRID | MIC,
        ),
        # Home Consumption Energy (Riemann sum)
        EnergyDashboardSensorMapping(
            source_key="house_load",
            source_key_pm="pm_total_house_load",
            target_key="home_consumption_energy",
            name="Home Consumption Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            skip_pm_individuals=True,
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Battery Charge Energy (GEN3-6 today)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_input_energy_today",
            target_key="battery_energy_charge",
            name="Battery Charge Energy",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Battery Charge Energy (GEN2 total)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_input_energy_total",
            target_key="battery_energy_charge",
            name="Battery Charge Energy",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN2,
        ),
        # Battery Discharge Energy (GEN3-6 today)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_output_energy_today",
            target_key="battery_energy_discharge",
            name="Battery Discharge Energy",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Battery Discharge Energy (GEN2 total)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_output_energy_total",
            target_key="battery_energy_discharge",
            name="Battery Discharge Energy",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN2,
        ),
        # Grid to Battery Energy (per inverter, aggregate in parallel)
        EnergyDashboardSensorMapping(
            source_key="e_charge_today",
            target_key="grid_to_battery_energy",
            name="Grid to Battery Energy",
            icon="mdi:transmission-tower-export",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Solar Production Energy (AC and Hybrid GEN2-6 today)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="today_s_solar_energy",
            target_key="solar_energy_production",
            name="Solar Production Energy",
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Solar Production Energy ( MIC today)
        EnergyDashboardSensorMapping(
            source_key="today_s_yield",
            target_key="solar_energy_production",
            name="Solar Production Energy",
            allowedtypes=MIC | GEN | GEN2 | GEN3 | GEN4,
        ),
        # Solar Production Energy (GEN1 Riemann sum)
        # GEN1 lacks native energy counters; integrate power and aggregate in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="solar_power_energy_dashboard",
            target_key="solar_energy_production",
            name="Solar Production Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            needs_aggregation=True,
            allowedtypes=AC | HYBRID | GEN,
        ),
    ],
)

EXTERNAL_SOURCE_TYPES: dict[str, UnitOfPower | None] = {
    "house_load": UnitOfPower.WATT,
    "measured_power": UnitOfPower.WATT,
    "generator_power": UnitOfPower.WATT,
}

plugin_instance = solax_plugin(
    plugin_name="SolaX",
    plugin_manufacturer="SolaX Power",
    SENSOR_TYPES=SENSOR_TYPES_MAIN,
    NUMBER_TYPES=NUMBER_TYPES,
    BUTTON_TYPES=BUTTON_TYPES,
    SELECT_TYPES=SELECT_TYPES,
    SWITCH_TYPES=SWITCH_TYPES,
    TIME_TYPES=TIME_TYPES,
    EXTERNAL_SOURCE_TYPES=EXTERNAL_SOURCE_TYPES,
    ENERGY_DASHBOARD_MAPPING=ENERGY_DASHBOARD_MAPPING,
    block_size=100,
    # order16=Endian.BIG,
    order32="little",
    auto_block_ignore_readerror=True,
    default_holding_scangroup=SCAN_GROUP_MEDIUM,
    default_input_scangroup=SCAN_GROUP_AUTO,  # SCAN_GROUP_MEDIUM for slow changing units like temperature, kWh, ...
    auto_default_scangroup=SCAN_GROUP_FAST,
    auto_slow_scangroup=SCAN_GROUP_MEDIUM,
)
