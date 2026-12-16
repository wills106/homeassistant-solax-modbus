import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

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
)
from homeassistant.helpers.entity import EntityCategory  # type: ignore[attr-defined]  # HA stubs incomplete

from custom_components.solax_modbus.const import (
    CONF_READ_DCB,
    CONF_READ_EPS,
    CONF_READ_PM,
    DEFAULT_READ_DCB,
    DEFAULT_READ_EPS,
    DEFAULT_READ_PM,
    REG_HOLDING,
    REG_INPUT,
    REGISTER_S16,
    REGISTER_S32,
    REGISTER_U16,
    REGISTER_U32,
    SCAN_GROUP_AUTO,
    SCAN_GROUP_DEFAULT,
    SCAN_GROUP_FAST,
    SCAN_GROUP_MEDIUM,
    TIME_OPTIONS_GEN4,
    BaseModbusButtonEntityDescription,
    BaseModbusNumberEntityDescription,
    BaseModbusSelectEntityDescription,
    BaseModbusSensorEntityDescription,
    BaseModbusSwitchEntityDescription,
    BaseModbusTimeEntityDescription,
    plugin_base,
    value_function_pv_power_total,
    value_function_time_hhmm,
    value_str_default,
)

from .pymodbus_compat import DataType, convert_from_registers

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
                _LOGGER.warning("PM U32 overflow %s: 0x%08X -> no previously known value. Setting to 0.", descr.key, value)
                return 0
            _LOGGER.debug("PM U32 overflow %s: 0x%08X -> keeping last value: %s", descr.key, value, last_value)
            return last_value

        # Store valid values for future use
        pm_last_known_values[descr.key] = value

    return value


MPPT3 = 0x40000
MPPT4 = 0x80000
MPPT5 = 0x100000
MPPT6 = 0x200000
MPPT8 = 0x400000
MPPT10 = 0x800000
ALL_MPPT_GROUP = MPPT3 | MPPT4 | MPPT5 | MPPT6 | MPPT8 | MPPT10

ALLDEFAULT = 0  # should be equivalent to AC | HYBRID | GEN2 | GEN3 | GEN4 | GEN5 | X1 | X3

# ======================= end of bitmask handling code =============================================

SENSOR_TYPES: Sequence["SolaXModbusSensorEntityDescription"] = []

# ====================== find inverter type and details ===========================================


async def async_read_serialnr(hub: Any, address: int) -> str | None:
    res = None
    inverter_data = None
    try:
        inverter_data = await hub.async_read_input_registers(unit=hub._modbus_addr, address=address, count=7, skip_recovery_holdoff=True)
        if inverter_data is not None and not inverter_data.isError():
            # Decode 7 registers (14 bytes) as string using clientless compat helper
            raw = convert_from_registers(inverter_data.registers[0:7], DataType.STRING, "big")  # type: ignore[attr-defined]  # DataType enum dynamic
            res = raw.decode("ascii", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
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
            data["firmware_dsp"] = int(registers[0])
            data["firmware_DSP_hardware_version"] = int(registers[1])
            data["firmware_dsp_major"] = int(registers[2])
            data["firmware_arm_major"] = int(registers[3])
            version = int(registers[5])
            data["firmware_arm"] = int(registers[6])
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
        data.pop("firmware_version_dsp", None)
        data.pop("firmware_version_arm", None)
        _LOGGER.debug("%s: Modbus protocol document version unavailable", hub.name)
        return 0

    if version >= 100:
        full_version_data = None
        try:
            full_version_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=0x7B, count=2)
            if full_version_data is not None and not full_version_data.isError():
                data["firmware_version_dsp"] = int(full_version_data.registers[0])
                data["firmware_version_arm"] = int(full_version_data.registers[1])
        except Exception:
            _LOGGER.debug("%s: attempt to read full firmware version failed data: %s", hub.name, full_version_data, exc_info=True)
    else:
        data.pop("firmware_version_dsp", None)
        data.pop("firmware_version_arm", None)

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


def value_function_house_load(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    inverter_power = int(datadict.get("inverter_power", 0))
    measured_power = int(datadict.get("measured_power", 0))
    meter_2_power = int(datadict.get("meter_2_measured_power", 0))
    result = inverter_power - measured_power + meter_2_power

    _LOGGER.debug(
        "[HOUSE_LOAD] Calculation: inverter_power=%sW measured_power=%sW meter_2_power=%sW result=%sW meter_1_direction=%s",
        inverter_power,
        measured_power,
        meter_2_power,
        result,
        datadict.get("meter_1_direction", "unknown"),
    )

    return result


def value_function_house_load_alt(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    return int(
        datadict.get("pv_power_total", 0)
        - datadict.get("battery_power_charge", 0)
        - datadict.get("measured_power", 0)
        + datadict.get("meter_2_measured_power", 0)
    )


def value_function_inverter_power_g5(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    return int(datadict.get("inverter_power_l1", 0)) + int(datadict.get("inverter_power_l2", 0)) + int(datadict.get("inverter_power_l3", 0))


def value_function_pm_total_inverter_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total inverter power in parallel mode (sum of all phases)."""
    l1_power: int | float | None = datadict.get("pm_activepower_l1", 0)
    l2_power: int | float | None = datadict.get("pm_activepower_l2", 0)
    l3_power: int | float | None = datadict.get("pm_activepower_l3", 0)

    # Handle None values from overflow protection
    if l1_power is None:
        l1_power = 0
    if l2_power is None:
        l2_power = 0
    if l3_power is None:
        l3_power = 0

    return int(l1_power + l2_power + l3_power)


def value_function_pm_total_pv_power(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    """Calculate total PV power in parallel mode (sum of all inverters)."""
    pv_power_1: int | float | None = datadict.get("pm_pv_power_1", 0)
    pv_power_2: int | float | None = datadict.get("pm_pv_power_2", 0)

    # Handle None values from overflow protection
    if pv_power_1 is None:
        pv_power_1 = 0
    if pv_power_2 is None:
        pv_power_2 = 0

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
    pm_inverter_power: int | float = (
        int(datadict.get("pm_activepower_l1", 0)) + int(datadict.get("pm_activepower_l2", 0)) + int(datadict.get("pm_activepower_l3", 0))
    )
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
    if rc_active != 0 and inverter_method != 0:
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


def value_function_battery_capacity_gen5(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    # Check if total capacity has a sane value, if so return that
    total_charge: int | float = datadict.get("battery_total_capacity_charge", 0)
    if total_charge > 0:
        return int(total_charge)
    # Otherwise try to use the correct battery capacity field
    bat1_charge: int | float = datadict.get("battery_1_capacity_charge", 0)
    bat2_charge: int | float = datadict.get("battery_2_capacity_charge", 0)
    # Use the lesser if both available
    if (bat1_charge > 0) and (bat2_charge > 0):
        return int(min(bat2_charge, bat1_charge))
    # Otherwise use whichever is available
    if bat1_charge > 0:
        return int(bat1_charge)  # batt 1 available, use that
    if bat2_charge > 0:
        return int(bat2_charge)  # batt 2 available, use that
    return 0


def value_function_software_version_g2(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return f"DSP v2.{datadict.get('firmware_dsp')} ARM v2.{datadict.get('firmware_arm')}"


def value_function_firmware_major_default(val: Any, default: int) -> Any:
    return default if val in (None, 0, "0") else val


def value_function_software_version_g3(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return (
        f"DSP v{value_function_firmware_major_default(datadict.get('firmware_dsp_major'), 3)}."
        f"{value_str_default(datadict.get('firmware_dsp'), '??'):>02} "
        f"ARM v{value_function_firmware_major_default(datadict.get('firmware_arm_major'), 3)}."
        f"{value_str_default(datadict.get('firmware_arm'), '??'):>02}"
    )


def value_function_software_version_g4(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return (
        f"DSP {value_str_default(datadict.get('firmware_dsp_major'), '?')}."
        f"{value_str_default(datadict.get('firmware_dsp'), '??'):>02} "
        f"ARM {value_str_default(datadict.get('firmware_arm_major'), '?')}."
        f"{value_str_default(datadict.get('firmware_arm'), '??'):>02}"
    )


def value_function_software_version_g5(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return (
        f"DSP {value_str_default(datadict.get('firmware_dsp_major'), '???'):>03}."
        f"{value_str_default(datadict.get('firmware_dsp'), '??'):>02} "
        f"ARM {value_str_default(datadict.get('firmware_arm_major'), '???'):>03}."
        f"{value_str_default(datadict.get('firmware_arm'), '??'):>02}"
    )


def value_function_modbus_protocol_version(datadict: dict[str, Any]) -> int:
    try:
        return int(datadict.get("modbus_protocol_version") or 0)
    except (TypeError, ValueError):
        return 0


def value_function_software_version_full(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    dsp = datadict.get("firmware_version_dsp")
    arm = datadict.get("firmware_version_arm")
    dsp_str = f"{dsp // 100}.{dsp % 100:02d}" if dsp is not None else "?.??"
    arm_str = f"{arm // 100}.{arm % 100:02d}" if arm is not None else "?.??"
    return f"DSP {dsp_str} ARM {arm_str}"


def value_function_software_version_protocol_aware(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    # FirmwareVersionModbus 100 means V001.00; newer protocol versions can use the combined 0x7B/0x7C registers.
    if (
        value_function_modbus_protocol_version(datadict) >= 100
        and datadict.get("firmware_version_dsp") is not None
        and datadict.get("firmware_version_arm") is not None
    ):
        return value_function_software_version_full(initval, descr, datadict)
    return value_function_software_version_g4(initval, descr, datadict)


def value_function_software_version_air_g3(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return f"DSP v2.{datadict.get('firmware_dsp')} ARM v1.{datadict.get('firmware_arm')}"


def value_function_software_version_air_g4(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return f"DSP {datadict.get('firmware_dsp')} ARM {datadict.get('firmware_arm')}"


def value_function_battery_voltage_cell_difference(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    return float(datadict.get("cell_voltage_high", 0)) - float(datadict.get("cell_voltage_low", 0))


# ================================= Button Declarations ============================================================

BUTTON_TYPES: Sequence["SolaxModbusButtonEntityDescription"] = []

# ================================= Number Declarations ============================================================

MAX_CURRENTS: list[tuple[str, int | float]] = []

NUMBER_TYPES: Sequence["SolaxModbusNumberEntityDescription"] = []

# ================================= Switch Declarations ============================================================

SWITCH_TYPES: Sequence["SolaXModbusSwitchEntityDescription"] = []

# ================================= Select Declarations ============================================================

SELECT_TYPES: Sequence["SolaxModbusSelectEntityDescription"] = []

# ================================= Sennsor Declarations ============================================================

SENSOR_TYPES_MAIN: list[SolaXModbusSensorEntityDescription] = [
    #####
    #
    # Holding
    #
    #####
    SolaXModbusSensorEntityDescription(
        key="charge_1_start",
        register=0x2580,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 1 Stop",
        key="charge_1_stop",
        register=0x2581,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 1 Start",
        key="discharge_1_start",
        register=0x2582,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 1 Stop",
        key="discharge_1_stop",
        register=0x2583,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 2 Start",
        key="charge_2_start",
        register=0x2584,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 2 Stop",
        key="charge_2_stop",
        register=0x2585,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 2 Start",
        key="discharge_2_start",
        register=0x2586,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 2 Stop",
        key="discharge_2_stop",
        register=0x2587,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 3 Start",
        key="charge_3_start",
        register=0x2580,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 3 Stop",
        key="charge_3_stop",
        register=0x2581,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 3 Start",
        key="discharge_3_start",
        register=0x2582,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 3 Stop",
        key="discharge_3_stop",
        register=0x2583,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    #####
    #
    # Input
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Grid Voltage",
        key="grid_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x100,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Voltage",
        key="inverter_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x103,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Frequency",
        key="inverter_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x106,
        scale=0.01,
        rounding=2,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Current",
        key="inverter_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x180,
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
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power",
        key="inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x183,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        order32="big",
        allowedtypes=AC | HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power Factor",
        key="powerfactor",
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER_FACTOR,
        register=0x12D,
        scale=0.001,
        rounding=3,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN,
    ),
    SolaXModbusSensorEntityDescription(
        name="Power Factor",
        key="powerfactor",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER_FACTOR,
        register=0x18F,
        scale=0.1,
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x200,
        scale={
            0: "Waiting",
            1: "Checking",
            2: "Normal Mode",
            3: "Fault Mode",
            4: "Permanent Fault Mode",
            5: "Update Mode",
            6: "EPS Check Mode",
            7: "EPS Mode",
            8: "Self Test",
            9: "Idle Mode",
            10: "Standby",
            33: "Normal(GEN)",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN2,
        icon="mdi:run",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Internal Temp",
        key="inverter_internal_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x202,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Temperature",
        key="inverter_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x203,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Temperature",
        key="pv_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x204,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x242,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 1",
        key="pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x28B,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 1",
        key="pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x28C,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x28D,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x28D,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        order32="big",
        allowedtypes=HYBRID | GEN2,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 2",
        key="pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x292,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 2",
        key="pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x293,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x294,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x294,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        order32="big",
        allowedtypes=HYBRID | GEN2,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x299,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID | GEN2,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x29A,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=HYBRID | GEN2,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x29B,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        order32="big",
        allowedtypes=HYBRID | GEN2,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        value_function=value_function_pv_power_total,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        depends_on=["pv_power_1", "pv_power_2", "pv_power_3"],
        allowedtypes=HYBRID | GEN2,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="EPS Voltage",
        key="eps_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x400,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="EPS Current",
        key="eps_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x401,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="EPS Power",
        key="eps_power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        register=0x402,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="EPS Frequency",
        key="eps_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x404,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        allowedtypes=AC | HYBRID | EPS,
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Voltage",
        key="generator_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x440,
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
        allowedtypes=HYBRID,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Current",
        key="generator_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x441,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Power",
        key="generator_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x442,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusSensorEntityDescription(
        name="Generator Frequency",
        key="generator_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x444,
        register_type=REG_INPUT,
        scale=0.01,
        rounding=2,
        icon="mdi:generator-stationary",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Voltage Charge",
        key="battery_voltage_charge",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0x480,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Current Charge",
        key="battery_current_charge",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0x481,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC,
        icon="mdi:current-dc",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Power Charge",
        key="battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x482,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID | GEN,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Power Charge",
        key="battery_power_charge",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x482,
        scale=0.1,
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        order32="big",
        allowedtypes=AC | HYBRID | GEN2,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x484,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Capacity",
        key="battery_capacity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x487,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Today",
        key="battery_input_energy_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:battery-arrow-up",
        register=0x488,
        register_type=REG_INPUT,
        scale=0.1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Input Energy Total",
        key="battery_input_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:battery-arrow-up",
        register=0x489,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,
        order32="big",
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Output Energy Today",
        key="battery_output_energy_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:battery-arrow-down",
        register=0x48B,
        register_type=REG_INPUT,
        scale=0.1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Output Energy Total",
        key="battery_output_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:battery-arrow-down",
        register=0x48C,
        register_type=REG_INPUT,
        scale=0.1,
        register_data_type=REGISTER_U32,
        order32="big",
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery",
        key="battery",
        register=0xC00,
        scale={
            0: "Not Connected",
            1: "TLR25/36",
            2: "GSL Lithium",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        icon="mdi:battery-unknown",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temp High",
        key="battery_temp_high",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xC07,
        register_type=REG_INPUT,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temp Low",
        key="battery_temp_low",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xC08,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Cell Voltage High",
        key="cell_voltage_high",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xC05,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Cell Voltage Low",
        key="cell_voltage_low",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xC06,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Voltage Cell Difference",
        key="battery_voltage_cell_difference",
        value_function=value_function_battery_voltage_cell_difference,
        depends_on=["cell_voltage_high", "cell_voltage_low"],
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
]

TIME_TYPES = [
    SolaXModbusTimeEntityDescription(
        name="Charge P1 Start",
        key="charge_1_start",
        register=0x2580,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P1 Stop",
        key="charge_1_stop",
        register=0x2581,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P1 Start",
        key="discharge_1_start",
        register=0x2582,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P1 Stop",
        key="discharge_1_stop",
        register=0x2583,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P2 Start",
        key="charge_2_start",
        register=0x2584,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P2 Stop",
        key="charge_2_stop",
        register=0x2585,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P2 Start",
        key="discharge_2_start",
        register=0x2586,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P2 Stop",
        key="discharge_2_stop",
        register=0x2587,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P3 Start",
        key="charge_3_start",
        register=0x2580,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge P3 Stop",
        key="charge_3_stop",
        register=0x2581,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P3 Start",
        key="discharge_3_start",
        register=0x2582,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge P3 Stop",
        key="discharge_3_stop",
        register=0x2583,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
]

# ============================ plugin declaration =================================================


@dataclass(kw_only=True)
class solax_lv_plugin(plugin_base):
    def isAwake(self, datadict: dict[str, Any]) -> bool:
        """determine if inverter is awake based on polled datadict"""
        # "Run" is the X1-Lite-LV (GEN2) wording, "Normal Mode" the X1-Hybrid-LV (GEN) one
        return datadict.get("run_mode", None) in ("Run", "Normal Mode")

    def wakeupButton(self) -> str:
        """in order to wake up  the inverter , press this button"""
        return "battery_awaken"

    async def async_determineInverterType(self, hub: Any, configdict: dict[str, Any]) -> int:
        # global SENSOR_TYPES
        _LOGGER.info("%s: trying to determine inverter type", hub.name)
        self.inverter_model = None
        seriesnumber = await async_read_serialnr(hub, 0x32)
        if not seriesnumber:
            _LOGGER.error("%s: cannot find any serial number(s)", hub.name)
            seriesnumber = "unknown"

        # derive invertertupe from seriiesnumber
        if seriesnumber.startswith("HL1050"):
            invertertype = HYBRID | GEN | X1  # X1-Hybrid-LV 5kW #2507
            self.inverter_model = f"X1-Hybrid-LV {seriesnumber[4:5]}.{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("HL1060"):
            invertertype = HYBRID | GEN | X1  # X1-Hybrid-LV 6kW
            self.inverter_model = f"X1-Hybrid-LV {seriesnumber[4:5]}.{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("10J080"):
            invertertype = HYBRID | GEN2 | X1  # X1-Lite-LV 6kW
            self.inverter_model = f"X1-Lite-LV {seriesnumber[4:5]}.{seriesnumber[5:6]}kW"
        else:
            invertertype = 0
            _LOGGER.error("unrecognized inverter type - serial number : %s", seriesnumber)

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
                if "firmware_dsp" in hub.data or "firmware_version_dsp" in hub.data:
                    hub.data["software_version"] = value_function_software_version_protocol_aware(0, None, hub.data)

            read_eps = configdict.get(CONF_READ_EPS, DEFAULT_READ_EPS)
            read_dcb = configdict.get(CONF_READ_DCB, DEFAULT_READ_DCB)
            read_pm = configdict.get(CONF_READ_PM, DEFAULT_READ_PM)
            if read_eps:
                invertertype = invertertype | EPS
            if read_dcb:
                invertertype = invertertype | DCB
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


# Energy Dashboard Virtual Device mapping
# Details: docs/solax/ENERGY_DASHBOARD_MAPPING_GEN1_GEN6.md
from .energy_dashboard import EnergyDashboardMapping, EnergyDashboardSensorMapping  # noqa: E402

ENERGY_DASHBOARD_MAPPING = EnergyDashboardMapping(
    plugin_name="solax",
    mappings=[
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
            allowedtypes=GEN2 | GEN3 | GEN4 | GEN5 | GEN6,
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
            allowedtypes=GEN3 | GEN4 | GEN5 | GEN6,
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
        # Grid Import Energy (GEN3-6 today)
        EnergyDashboardSensorMapping(
            source_key="today_s_import_energy",
            target_key="grid_energy_import",
            name="Grid Import Energy",
            skip_pm_individuals=True,
            allowedtypes=GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Grid Import Energy (GEN2 total)
        EnergyDashboardSensorMapping(
            source_key="grid_import_total",
            target_key="grid_energy_import",
            name="Grid Import Energy",
            skip_pm_individuals=True,
            allowedtypes=GEN2,
        ),
        # Grid Import Energy (GEN1 Riemann sum)
        # GEN1 lacks native energy counters; integrate power to derive energy.
        EnergyDashboardSensorMapping(
            source_key="grid_power_energy_dashboard",
            target_key="grid_energy_import",
            name="Grid Import Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            allowedtypes=GEN,
        ),
        # Grid Export Energy (GEN3-6 today)
        EnergyDashboardSensorMapping(
            source_key="today_s_export_energy",
            target_key="grid_energy_export",
            name="Grid Export Energy",
            skip_pm_individuals=True,
            allowedtypes=GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Grid Export Energy (GEN2 total)
        EnergyDashboardSensorMapping(
            source_key="grid_export_total",
            target_key="grid_energy_export",
            name="Grid Export Energy",
            skip_pm_individuals=True,
            allowedtypes=GEN2,
        ),
        # Grid Export Energy (GEN1 Riemann sum)
        # GEN1 export is derived from power; filter to export-only portion.
        EnergyDashboardSensorMapping(
            source_key="grid_power_energy_dashboard",
            target_key="grid_energy_export",
            name="Grid Export Energy",
            use_riemann_sum=True,
            filter_function=lambda v: abs(min(0, v)),
            allowedtypes=GEN,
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
            allowedtypes=GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Battery Charge Energy (GEN2 total)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_input_energy_total",
            target_key="battery_energy_charge",
            name="Battery Charge Energy",
            needs_aggregation=True,
            allowedtypes=GEN2,
        ),
        # Battery Discharge Energy (GEN3-6 today)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_output_energy_today",
            target_key="battery_energy_discharge",
            name="Battery Discharge Energy",
            needs_aggregation=True,
            allowedtypes=GEN3 | GEN4 | GEN5 | GEN6,
        ),
        # Battery Discharge Energy (GEN2 total)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="battery_output_energy_total",
            target_key="battery_energy_discharge",
            name="Battery Discharge Energy",
            needs_aggregation=True,
            allowedtypes=GEN2,
        ),
        # Grid to Battery Energy (per inverter, aggregate in parallel)
        EnergyDashboardSensorMapping(
            source_key="e_charge_today",
            target_key="grid_to_battery_energy",
            name="Grid to Battery Energy",
            icon="mdi:transmission-tower-export",
            needs_aggregation=True,
            allowedtypes=GEN3 | GEN4 | GEN5 | GEN6,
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
            allowedtypes=MIC | GEN | GEN2 | GEN4,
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

plugin_instance = solax_lv_plugin(
    plugin_name="SolaX",
    plugin_manufacturer="SolaX Power",
    SENSOR_TYPES=SENSOR_TYPES_MAIN,
    NUMBER_TYPES=NUMBER_TYPES,
    BUTTON_TYPES=BUTTON_TYPES,
    SELECT_TYPES=SELECT_TYPES,
    SWITCH_TYPES=SWITCH_TYPES,
    TIME_TYPES=TIME_TYPES,
    ENERGY_DASHBOARD_MAPPING=[],
    block_size=100,
    # order16=Endian.BIG,
    order32="little",
    auto_block_ignore_readerror=True,
    default_holding_scangroup=SCAN_GROUP_MEDIUM,
    default_input_scangroup=SCAN_GROUP_AUTO,  # SCAN_GROUP_MEDIUM for slow changing units like temperature, kWh, ...
    auto_default_scangroup=SCAN_GROUP_FAST,
    auto_slow_scangroup=SCAN_GROUP_MEDIUM,
)
