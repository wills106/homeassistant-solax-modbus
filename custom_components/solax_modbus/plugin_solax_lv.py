import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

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
    UnitOfReactivePower,
    UnitOfTemperature,
)
from homeassistant.helpers.entity import EntityCategory  # type: ignore[attr-defined]  # HA stubs incomplete

from custom_components.solax_modbus.const import (
    CONF_READ_EPS,
    DEFAULT_READ_EPS,
    MAX_PVSTRINGS,
    REG_HOLDING,
    REG_INPUT,
    REGISTER_S16,
    REGISTER_S32,
    REGISTER_STR,
    REGISTER_U16,
    REGISTER_U32,
    REGISTER_WORDS,
    SCAN_GROUP_AUTO,
    SCAN_GROUP_DEFAULT,
    SCAN_GROUP_FAST,
    SCAN_GROUP_MEDIUM,
    TIME_OPTIONS_GEN4,
    WRITE_DATA_LOCAL,
    WRITE_MULTI_MODBUS,
    BaseModbusButtonEntityDescription,
    BaseModbusNumberEntityDescription,
    BaseModbusSelectEntityDescription,
    BaseModbusSensorEntityDescription,
    BaseModbusSwitchEntityDescription,
    BaseModbusTimeEntityDescription,
    plugin_base,
    value_function_measured_power,
    value_function_pv_power_total,
    value_function_rtc_ymd_bytes,
    value_function_sync_rtc_ymd_bytes,
    value_function_time_hhmm,
)

from .pymodbus_compat import DataType, convert_from_registers

_LOGGER = logging.getLogger(__name__)


try:
    from homeassistant.const import UnitOfReactiveEnergy

    _HAS_REACTIVE_ENERGY = True
except ImportError:
    _HAS_REACTIVE_ENERGY = False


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

GEN = 0x0001  # base generation
GEN2 = 0x0002
ALL_GEN_GROUP = GEN | GEN2

X1 = 0x0100
X3 = 0x0200
ALL_X_GROUP = X1 | X3

AC = 0x800
HYBRID = 0x1000
ALL_TYPE_GROUP = AC | HYBRID

EPS = 0x8000
ALL_EPS_GROUP = EPS

PM = 0x20000
ALL_PM_GROUP = PM

MPPT3 = 0x40000
ALL_MPPT_GROUP = MPPT3

ALLDEFAULT = 0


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

    - software_version: remove prefix
    - battery_capacity: treat zero SoC as invalid and use last known value.
    """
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
    elif descr.key == "software_version":
        value = str(value).replace("LVESS_", "")

    return value


def scale_function_clamp_positive_div10(initval: Any, descr: Any, datadict: dict[str, Any]) -> int | float:
    return max(float(initval) / 10, 0)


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


# ================================= Active When Groupings ============================================================

# For lead-acid type batteries
ACTIVE_WHEN_LEADACID = {
    "battery_type": (
        "AGM",
        "FLD",
        "TBL",
        "User Define",
    )
}

# For lithium type batteries
ACTIVE_WHEN_LITHIUM = {
    "battery_type": (
        "Solax-LV",
        "PylonTech",
        "Volta",
        "Lemoen",
        "Lanni",
        "Soluna",
        "Cyclone",
        "SC_Li",
        "HuaWei",
    )
}

# When the BMS reports connected
ACTIVE_WHEN_BMS_CONNECTED = {
    "bms_comm_state": (
        "TLR25/36",
        "GSL Lithium",
    ),
}

# For SolaX-LV battery BMS registers
ACTIVE_WHEN_BMS_SOLAX_LV = {
    "battery_type": ("Solax-LV",),
    **ACTIVE_WHEN_BMS_CONNECTED,
}

# For SC_LI style battery BMS registers
ACTIVE_WHEN_BMS_SC_LI = {
    "battery_type": ("SC_Li",),
    **ACTIVE_WHEN_BMS_CONNECTED,
}

# Suffixes for BMS registers
BMS_SUFFIXES = ("solaxlv", "scli")


# ====================================== Computed value functions  =================================================


def value_function_hardware_version_g1(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen1"


def value_function_hardware_version_g2(initval: int, descr: Any, datadict: dict[str, Any]) -> str | None:
    return "Gen2"


def value_function_house_load(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    inverter_power = int(datadict.get("inverter_power", 0))
    measured_power = int(datadict.get("measured_power", 0))
    result = inverter_power - measured_power

    _LOGGER.debug("[HOUSE_LOAD] Calculation: inverter_power=%sW measured_power=%sW result=%sW", inverter_power, measured_power, result)

    return result


def value_function_battery_voltage_cell_difference(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float:
    bms_group = descr.key[descr.key.rindex("_") + 1 :]
    return float(datadict.get(f"bms_cell_voltage_high_{bms_group}", 0)) - float(datadict.get(f"bms_cell_voltage_low_{bms_group}", 0))


def value_function_battery_capacity(initval: int, descr: Any, datadict: dict[str, Any]) -> float | None:
    # If the BMS reports connected, try to use a BMS register
    if datadict.get("bms_comm_state") not in (None, "Not Connected"):
        try:
            battery_capacity = next(iter(soc for sfx in BMS_SUFFIXES if (soc := datadict.get(f"bms_soc_{sfx}")) is not None), None)
            if battery_capacity is not None:
                return float(battery_capacity)
        finally:
            pass
    # Otherwise fail back to raw register
    return datadict.get("battery_capacity_raw")


# ================================= Button Declarations ============================================================

BUTTON_TYPES: Sequence["SolaxModbusButtonEntityDescription"] = [
    SolaxModbusButtonEntityDescription(
        name="Sync RTC",
        key="sync_rtc",
        register=0x2280,
        allowedtypes=AC | HYBRID,
        write_method=WRITE_MULTI_MODBUS,
        icon="mdi:home-clock",
        value_function=value_function_sync_rtc_ymd_bytes,
    ),
]

# ================================= Number Declarations ============================================================

MAX_CURRENTS: list[tuple[str, int | float]] = [
    ("HL1030", 75),
    ("HL1037", 75),
    ("HL1040", 75),
    ("HL1050", 120),
    ("HL1060", 120),
    ("10J080", 190),
]

NUMBER_TYPES: Sequence["SolaxModbusNumberEntityDescription"] = [
    ###
    #
    # Data only number types
    #
    ###
    SolaxModbusNumberEntityDescription(
        name="Config Measured Power Offset",
        key="measured_power_offset",
        allowedtypes=AC | HYBRID,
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
        allowedtypes=AC | HYBRID,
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
        name="Battery Charge Max Current",
        key="battery_charge_max_current",
        register=0x2504,
        fmt="f",
        native_min_value=2,
        native_max_value=250,  # universal default
        native_step=1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Discharge Max Current",
        key="battery_discharge_max_current",
        register=0x2505,
        fmt="f",
        native_min_value=2,
        native_max_value=250,  # universal default
        native_step=1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Charge Max Voltage",
        key="battery_charge_max_voltage",
        register=0x2506,
        fmt="i",
        native_min_value=49,
        native_max_value=60,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Charge Float Voltage",
        key="battery_charge_float_voltage",
        register=0x2507,
        fmt="i",
        native_min_value=49,
        native_max_value=59,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-medium",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Discharge Min Voltage",
        key="battery_discharge_min_voltage",
        register=0x2508,
        fmt="i",
        native_min_value=40,
        native_max_value=52,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Discharge Target Voltage",
        key="battery_discharge_target_voltage",
        register=0x2509,
        fmt="i",
        native_min_value=40,
        native_max_value=52,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Battery Discharge Target SoC",
        key="battery_discharge_target_soc",
        register=0x250A,
        fmt="i",
        native_min_value=5,
        native_max_value=40,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Return to Utility SoC",
        key="return_to_utility_soc",
        register=0x2511,
        fmt="i",
        native_min_value=10,
        native_max_value=80,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Return to Battery SoC",
        key="return_to_battery_soc",
        register=0x2512,
        fmt="i",
        native_min_value=20,
        native_max_value=90,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Min SoC",
        key="eps_min_soc",
        device_group="eps",
        register=0x2515,
        fmt="i",
        native_min_value=10,
        native_max_value=25,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | EPS,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Restart SoC",
        key="eps_restart_soc",
        device_group="eps",
        register=0x2516,
        fmt="i",
        native_min_value=15,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID | EPS,
        icon="mdi:battery-charging-medium",
    ),
    SolaxModbusNumberEntityDescription(
        name="Max Utility Charge Current",
        key="max_utility_charge_current",
        register=0x2517,
        fmt="f",
        native_min_value=2,
        native_max_value=250,  # universal default
        native_step=1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        allowedtypes=AC | HYBRID,
        max_exceptions=MAX_CURRENTS,
        icon="mdi:current-dc",
    ),
    SolaxModbusNumberEntityDescription(
        name="Return to Utility Voltage",
        key="return_to_utility_voltage",
        register=0x2518,
        fmt="i",
        native_min_value=42,
        native_max_value=52,
        native_step=1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Return to Battery Voltage",
        key="return_to_battery_voltage",
        register=0x2519,
        fmt="i",
        native_min_value=48,
        native_max_value=59,
        native_step=1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 1 Target SoC",
        key="discharge_1_target_soc",
        register=0x258F,
        fmt="i",
        native_min_value=10,
        native_max_value=40,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 2 Target SoC",
        key="discharge_2_target_soc",
        register=0x2590,
        fmt="i",
        native_min_value=10,
        native_max_value=40,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 3 Target SoC",
        key="discharge_3_target_soc",
        register=0x2591,
        fmt="i",
        native_min_value=10,
        native_max_value=40,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 1 Target SoC",
        key="charge_1_target_soc",
        register=0x2592,
        fmt="i",
        native_min_value=20,
        native_max_value=99,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 2 Target SoC",
        key="charge_2_target_soc",
        register=0x2593,
        fmt="i",
        native_min_value=20,
        native_max_value=99,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 3 Target SoC",
        key="charge_3_target_soc",
        register=0x2594,
        fmt="i",
        native_min_value=20,
        native_max_value=99,
        native_step=1,
        active_when=ACTIVE_WHEN_LITHIUM,
        native_unit_of_measurement=PERCENTAGE,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 1 Target Voltage",
        key="discharge_1_target_voltage",
        register=0x259B,
        fmt="i",
        native_min_value=40,
        native_max_value=52,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 2 Target Voltage",
        key="discharge_2_target_voltage",
        register=0x259C,
        fmt="i",
        native_min_value=40,
        native_max_value=52,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 3 Target Voltage",
        key="discharge_3_target_voltage",
        register=0x259D,
        fmt="i",
        native_min_value=40,
        native_max_value=52,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 1 Target Voltage",
        key="charge_1_target_voltage",
        register=0x259E,
        fmt="i",
        native_min_value=20,
        native_max_value=60,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 2 Target Voltage",
        key="charge_2_target_voltage",
        register=0x259F,
        fmt="i",
        native_min_value=20,
        native_max_value=60,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 3 Target Voltage",
        key="charge_3_target_voltage",
        register=0x25A0,
        fmt="i",
        native_min_value=20,
        native_max_value=60,
        native_step=0.1,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 1 Max Power",
        key="charge_1_max_power",
        register=0x2595,
        fmt="i",
        native_min_value=0,
        native_max_value=12000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 2 Max Power",
        key="charge_2_max_power",
        register=0x2596,
        fmt="i",
        native_min_value=0,
        native_max_value=12000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Charge 3 Max Power",
        key="charge_3_max_power",
        register=0x2597,
        fmt="i",
        native_min_value=0,
        native_max_value=12000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging-high",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 1 Max Power",
        key="discharge_1_max_power",
        register=0x2598,
        fmt="i",
        native_min_value=0,
        native_max_value=12000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 2 Max Power",
        key="discharge_2_max_power",
        register=0x2599,
        fmt="i",
        native_min_value=0,
        native_max_value=12000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolaxModbusNumberEntityDescription(
        name="Discharge 3 Max Power",
        key="discharge_3_max_power",
        register=0x259A,
        fmt="i",
        native_min_value=0,
        native_max_value=12000,
        native_step=1,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging-low",
    ),
]

# ================================= Switch Declarations ============================================================

SWITCH_TYPES: Sequence["SolaXModbusSwitchEntityDescription"] = []

# ================================= Select Declarations ============================================================

SELECT_TYPES: Sequence["SolaxModbusSelectEntityDescription"] = [
    ###
    #
    #  Data only select types
    #
    ###
    SolaxModbusSelectEntityDescription(
        name="External House Load Source",
        key="external_house_load_source",
        write_method=WRITE_DATA_LOCAL,
        initvalue=None,  # empty = no source, derived value used
        dynamic_options=True,
        dynamic_device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:home-lightning-bolt-outline",
        allowedtypes=AC | HYBRID,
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
        allowedtypes=AC | HYBRID,
    ),
    SolaxModbusSelectEntityDescription(
        name="External Battery Capacity Source",
        key="external_battery_capacity_source",
        write_method=WRITE_DATA_LOCAL,
        initvalue=None,
        dynamic_options=True,
        dynamic_device_class=SensorDeviceClass.BATTERY,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:battery-sync",
        allowedtypes=AC | HYBRID,
    ),
    ###
    #
    #  Normal select types
    #
    ###
    SolaxModbusSelectEntityDescription(
        name="Q Curve",
        key="q-curve",
        register=0x230B,
        option_dict={
            0: "Off",
            1: "FixQPower",
            4: "PF(p)",
            5: "Q(u)",
        },
        allowedtypes=AC | HYBRID,
        entity_registry_enabled_default=False,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Work Mode",
        key="work_mode",
        register=0x250B,
        option_dict={
            0: "Backup",
            1: "Self Use",
            3: "Force Time Use",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charge Source",
        key="charge_source",
        register=0x251A,
        option_dict={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Load First Enable",
        key="load_first_enable",
        register=0x2521,
        option_dict={
            0: "Self Use",
            1: "Battery First",
            2: "Load First",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charge 1 Source",
        key="charge_1_source",
        register=0x258C,
        option_dict={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charge 2 Source",
        key="charge_2_source",
        register=0x258D,
        option_dict={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaxModbusSelectEntityDescription(
        name="Charge 3 Source",
        key="charge_3_source",
        register=0x258E,
        option_dict={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
]

# ================================= Sennsor Declarations ============================================================

SENSOR_TYPES_MAIN: list[SolaXModbusSensorEntityDescription] = [
    #####
    #
    # Holding
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Safety code",
        key="safety_code",
        register=0x2100,
        scale={
            0: "Britain",
            7: "India",
            16: "Other",
            22: "Philippine",
            23: "Vietnam",
            24: "Pakistan",
            40: "Uzbekistan",
            62: "User Define Country 60Hz",
            63: "User Define",
            65: "Syria",
            66: "Lebanon",
            74: "Sourthafrica",
            78: "PEA_Thailand",
            79: "MEA_Thailand",
            86: "Ukraine",
            87: "Jordan",
            88: "Myanmar",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        name="RTC",
        key="rtc",
        register=0x2280,
        register_data_type=REGISTER_WORDS,
        wordcount=3,
        scale=value_function_rtc_ymd_bytes,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock",
    ),
    SolaXModbusSensorEntityDescription(
        key="q-curve",
        register=0x230B,
        scale={
            0: "Off",
            1: "FixQPower",
            4: "PF(p)",
            5: "Q(u)",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Type",
        key="battery_type",
        register=0x2500,
        scale={
            # Lead Acid
            0xAA: "AGM",
            0xAB: "FLD",
            0xAC: "TBL",
            0xFA: "User Define",
            # Lithium
            0xEA: "Solax-LV",
            0xED: "PylonTech",
            0xEB: "Volta",
            0xEC: "Lemoen",
            0xEE: "Lanni",
            0x81: "SC_Li",
            0x82: "Soluna",
            # 0x??: "Cyclone",
            # 0x??: "HuaWei",
        },
        allowedtypes=AC | HYBRID,
        icon="mdi:dip-switch",
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_charge_max_current",
        register=0x2504,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_discharge_max_current",
        register=0x2505,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_charge_max_voltage",
        register=0x2506,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_charge_float_voltage",
        register=0x2507,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_discharge_min_voltage",
        register=0x2508,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_discharge_target_voltage",
        register=0x2509,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_discharge_target_soc",
        register=0x250A,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="work_mode",
        register=0x250B,
        scale={
            0: "Backup",
            1: "Self Use",
            3: "Force Time Use",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="return_to_utility_soc",
        register=0x2511,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="return_to_battery_soc",
        register=0x2512,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="eps_min_soc",
        device_group="eps",
        register=0x2515,
        allowedtypes=AC | HYBRID | EPS,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="eps_restart_soc",
        device_group="eps",
        register=0x2516,
        allowedtypes=AC | HYBRID | EPS,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="max_utility_charge_current",
        register=0x2517,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="return_to_utility_voltage",
        register=0x2518,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="return_to_battery_voltage",
        register=0x2519,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_source",
        register=0x251A,
        scale={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="load_first_enable",
        register=0x2521,
        scale={
            0: "Self Use",
            1: "Battery First",
            2: "Load First",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_1_start",
        register=0x2580,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_1_stop",
        register=0x2581,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_1_start",
        register=0x2582,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_1_stop",
        register=0x2583,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_2_start",
        register=0x2584,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_2_stop",
        register=0x2585,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_2_start",
        register=0x2586,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_2_stop",
        register=0x2587,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_3_start",
        register=0x2588,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_3_stop",
        register=0x2589,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_3_start",
        register=0x258A,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_3_stop",
        register=0x258B,
        scale=value_function_time_hhmm,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_1_source",
        register=0x258C,
        scale={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_2_source",
        register=0x258D,
        scale={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_3_source",
        register=0x258E,
        scale={
            0: "PV Only",
            2: "PV Then Utility",
            3: "PV And Utility",
        },
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_1_target_soc",
        register=0x258F,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_2_target_soc",
        register=0x2590,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_3_target_soc",
        register=0x2591,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_1_target_soc",
        register=0x2592,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_2_target_soc",
        register=0x2593,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_3_target_soc",
        register=0x2594,
        active_when=ACTIVE_WHEN_LITHIUM,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_1_max_power",
        register=0x2595,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_2_max_power",
        register=0x2596,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_3_max_power",
        register=0x2597,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_1_max_power",
        register=0x2598,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_2_max_power",
        register=0x2599,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_3_max_power",
        register=0x259A,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_1_target_voltage",
        register=0x259B,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_2_target_voltage",
        register=0x259C,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="discharge_3_target_voltage",
        register=0x259D,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_1_target_voltage",
        register=0x259E,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_2_target_voltage",
        register=0x259F,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        key="charge_3_target_voltage",
        register=0x25A0,
        scale=0.1,
        active_when=ACTIVE_WHEN_LEADACID,
        allowedtypes=AC | HYBRID,
        internal=True,
    ),
    #####
    #
    # Input
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Manufacturer",
        key="manufacturer_name",
        register=0x02,
        register_data_type=REGISTER_STR,
        wordcount=7,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Model Number",
        key="model_number",
        register=0x12,
        register_data_type=REGISTER_STR,
        wordcount=7,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Firmware Version",
        key="software_version",
        register=0x22,
        register_data_type=REGISTER_STR,
        wordcount=7,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Rated Output Power",
        key="inverter_power_type",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        register=0x43,
        scale=100,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolaXModbusSensorEntityDescription(
        name="Dongle Serial Number",
        key="dongle_serial_number",
        register=0x60,
        register_data_type=REGISTER_STR,
        wordcount=5,
        register_type=REG_INPUT,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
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
        name="Grid Import Today",
        key="today_s_import_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x108,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Import Total",
        key="grid_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x10A,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export Today",
        key="today_s_export_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x10C,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Export Total",
        key="grid_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x10E,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Solar Energy",
        key="total_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x0110,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Solar Energy",
        key="today_s_solar_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x0112,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=HYBRID,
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
        register=0x183,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power Reactive",
        key="inverter_power_reactive",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x0185,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power Apparent",
        key="inverter_power_apparent",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x0187,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Today's Yield",
        key="today_s_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x0189,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Total Yield",
        key="total_yield",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=0x018A,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_U32,
        rounding=1,
        allowedtypes=AC | HYBRID,
    ),
    *(
        []
        if not _HAS_REACTIVE_ENERGY
        else [
            SolaXModbusSensorEntityDescription(
                name="Today's Yield Reactive",
                key="today_s_yield_reactive",
                native_unit_of_measurement=UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR,
                device_class=SensorDeviceClass.REACTIVE_ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                register=0x018C,
                scale=0.1,
                register_type=REG_INPUT,
                register_data_type=REGISTER_S16,
                rounding=1,
                allowedtypes=AC | HYBRID,
            ),
            SolaXModbusSensorEntityDescription(
                name="Total Yield Reactive",
                key="total_yield_reactive",
                native_unit_of_measurement=UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR,
                device_class=SensorDeviceClass.REACTIVE_ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                register=0x018D,
                scale=0.1,
                register_type=REG_INPUT,
                register_data_type=REGISTER_U32,
                rounding=1,
                allowedtypes=AC | HYBRID,
            ),
        ]
    ),
    SolaXModbusSensorEntityDescription(
        name="Inverter Power Factor",
        key="powerfactor",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER_FACTOR,
        register=0x18F,
        scale=0.001,
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Run Mode",
        key="run_mode",
        register=0x200,
        scale={
            0: "Init",
            1: "Idle",
            2: "Start",
            3: "Run",
            4: "Stop",
            5: "Upgrade",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID | GEN,
        icon="mdi:run",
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
        name="MPPT Temperature",
        key="pv_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x204,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="Fault Code",
        key="fault_code",
        register=0x217,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale={
            0: "No Fault",
            1: "Isolation Fault",
            2: "Meter Fault",
            3: "REMOTE_TURN_OFF",
            4: "Grid Freq Mismatch",
            5: "GND_CONN_FAIL",
            6: "Arc Fault",
            7: "EPS Overload Fault",
            8: "EPS Overload Fault",
            9: "EPS Overload Fault",
            10: "Overload Self-lock",
            13: "BuckBst  Mode Fault",
            15: "Aux Power Volt Fault",
            16: "DC Source Mode Fault",
            17: "EPS Overload Fault",
            18: "EPS Overload Fault",
            19: "EPS Overload Fault",
            20: "PV1 Reversed",
            21: "PV2 Reversed",
            22: "PV3 Reversed",
            23: "MPPT1 Over Voltage",
            24: "MPPT2 Over Voltage",
            25: "MPPT3 Over Voltage",
            26: "EPS Overload Fault",
            40: "Bat Type Error",
            41: "Bat Voltage Fault",
            44: "Low Bat SOC",
            45: "EPS Overload Fault",
            51: "Grid Voltage Fault",
            52: "Grid Voltage Fault",
            53: "Grid Voltage Fault",
            54: "Grid Voltage Fault",
            55: "Ac10mins Volt Fault",
            57: "Grid Frequency Fault",
            58: "Grid Frequency Fault",
            59: "Grid Frequency Fault",
            60: "Grid Frequency Fault",
            61: "Grid Voltage Fault",
            62: "Grid Voltage Fault",
            63: "Grid Frequency Fault",
            64: "Grid Frequency Fault",
            70: "BST1 Software OCP",
            71: "BST2 Software OCP",
            72: "BST3 Software OCP",
            73: "Tz Protect Fault",
            74: "Tz Protect Fault",
            75: "Tz Protect Fault",
            77: "Tz Protect Fault",
            78: "BuckBst Software OCP",
            79: "BuckBst Software OVP",
            80: "BuckBst Software UVP",
            81: "Tz Protect Fault",
            82: "LLC Start Fail",
            83: "BuckBst Start Fail",
            85: "DC Bus Init Fail",
            86: "Tz Protect Fault",
            87: "DC Bus Overvoltage",
            88: "DC Bus Undervoltage",
            92: "BuckBst Soft Start Fail",
            100: "INV PLL Fail (Restart)",
            101: "INV Relay Fault",
            104: "EPS Overload Fault",
            105: "INV Software OCP",
            106: "EPS Overload Fault",
            107: "EPS Overload Fault",
            108: "DCI OCP Fault",
            109: "DCV OVP Fault",
            110: "EPS Overload Fault",
            111: "CT/Meter Check Fault",
            112: "GFCI Fault",
            113: "INV Frequent OCP",
            114: "INV DM OCP",
            115: "INV_SW_OVP",
            116: "Gen Voltage PLL Fail",
            117: "Gen Overload",
            130: "INV Overheat",
            131: "PV Overheat",
            132: "LLC Overheat",
            133: "High Ambient Temp",
            134: "Bat Plate Hot (+)",
            135: "Bat Plate Hot (-)",
            140: "Type Model Error",
            145: "Para Slave Fault",
            146: "Para CAN Fault",
            147: "Para Sync Fault",
            150: "Cell Overvoltage",
            151: "Cell Undervoltage",
            152: "High Cell Vol Diff",
            153: "HVB Overvoltage",
            154: "HVB Undervoltage",
            155: "Overtemp Fault",
            156: "Self-check Fault",
            157: "Main Relay Stuck (+)",
            158: "Main Relay Open(+)",
            159: "Main Relay Stuck (-)",
            160: "Main Relay Open(-)",
            161: "Precharge Fail",
            162: "Cell Sample Fault",
            163: "Temp Sample Fault",
            164: "System Fault",
            165: "Dischrg Overcurrent",
            166: "Chrg Overcurrent",
            167: "AFE Comm Fault",
            168: "INV Comm Fault",
            169: "Mid Comm Fault",
            170: "Voltage Sensor Fault",
            171: "ID Duplicate",
            172: "Low Temp Fault",
            173: "Current Sensor Fault",
            174: "Power Line Open",
            175: "Flash Error",
            176: "AFE Protect Fault",
            177: "Charge Request Fault",
            178: "Insulation Fault",
            179: "MOS Hot Fault",
            200: "Bat Volt Out Limit",
            201: "PV Volt Out Limit",
            202: "Low Grid Bat SOC",
            203: "Low EPS Bat SOC",
            204: "INV Power De-rate",
            205: "Bat Chrg De-rate",
            206: "Bat Dischrg De-rate",
            207: "Bat Float Charge",
            208: "Bat Recharge",
            209: "Bat Power Config",
            210: "Boost CV Mode",
            211: "PV De-rate, Inv Limit",
            212: "PV De-rate, Rev Flow Alarm",
            213: "PV De-rate, Chrg Limit",
            214: "PV De-rate, Curr Limit",
            215: "Inter Fan Fault",
            240: "FAN1 Fault",
            241: "FAN2 Fault",
            242: "FAN3 Fault",
            243: "DSP Upgrade Failed",
            244: "ARM Upgrade Failed",
            245: "SMCU Upgrade Failed",
            246: "Meter1 Lost",
            247: "CT1 Lost",
            249: "BMS Lost",
            250: "Meter2 Lost",
            251: "CT2 Lost",
            252: "ARC Upgrade Failed",
            253: "ARC Self Test Fault",
            254: "ARC HW Fault",
        },
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        icon="mdi:alert-circle",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x242,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Count",
        key="mppt_count",
        register=0x280,
        register_type=REG_INPUT,
        allowedtypes=HYBRID | GEN2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Enabled",
        key="mppt",
        register=0x281,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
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
        register_data_type=REGISTER_S32,
        allowedtypes=HYBRID,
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
        register_data_type=REGISTER_S32,
        allowedtypes=HYBRID,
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
        allowedtypes=HYBRID | MPPT3,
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
        allowedtypes=HYBRID | MPPT3,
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
        allowedtypes=HYBRID | MPPT3,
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
        scale=0.1,
        rounding=1,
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
        rounding=1,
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
        scale=0.1,
        register_type=REG_INPUT,
        rounding=1,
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
        rounding=1,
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
        rounding=1,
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
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
        icon="mdi:battery-charging",
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x484,
        scale=0.1,
        rounding=1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_capacity_raw",
        native_unit_of_measurement=PERCENTAGE,
        register=0x487,
        scale=0.1,
        register_type=REG_INPUT,
        internal=True,
        allowedtypes=AC | HYBRID | GEN2,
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
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        key="battery_capacity_raw",
        native_unit_of_measurement=PERCENTAGE,
        register=0x48D,
        scale=0.1,
        register_type=REG_INPUT,
        internal=True,
        allowedtypes=AC | HYBRID | GEN,
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Raw Total",
        key="pv_power_raw_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x508,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=scale_function_clamp_positive_div10,
        allowedtypes=HYBRID,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power",
        key="meter_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x550,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Sync Inverter Power",
        key="sync_inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x552,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Sync Battery Power",
        key="sync_battery_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x554,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Sync Generator Power",
        key="sync_generator_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x055F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="CT 1 Measured Power",
        key="ct_1_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x68E,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="CT 2 Measured Power",
        key="ct_2_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x68F,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 1 Measured Power",
        key="meter_1_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x690,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Meter 2 Measured Power",
        key="meter_2_measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x691,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    #####
    #
    # SolaX Battery BMS Registers
    #
    #####
    # BMS Range (0xC00-0xFFF) seems device dependent, so gate them
    # based on the battery type. Each group must have unique ID
    # which ends with a value from BMS_SUFFIXES. The only common
    # register is 0xC00 which determines whether a BMS is connected.
    SolaXModbusSensorEntityDescription(
        name="BMS Comm State",
        key="bms_comm_state",
        register=0xC00,
        scale={
            0: "Not Connected",
            1: "TLR25/36",
            2: "GSL Lithium",
        },
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:battery-unknown",
    ),
    # Solax-LV specific
    SolaXModbusSensorEntityDescription(
        name="BMS Battery SoC",
        key="bms_soc_solaxlv",
        native_unit_of_measurement=PERCENTAGE,
        register=0xC04,
        register_type=REG_INPUT,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Cell Voltage High",
        key="bms_cell_voltage_high_solaxlv",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xC05,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=2,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Cell Voltage Low",
        key="bms_cell_voltage_low_solaxlv",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xC06,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=2,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Battery Temp High",
        key="bms_battery_temp_high_solaxlv",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xC07,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Battery Temp Low",
        key="bms_battery_temp_low_solaxlv",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xC08,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Max Charge Current",
        key="bms_max_charge_current_solaxlv",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0xC09,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Max Discharge Current",
        key="bms_max_discharge_current_solaxlv",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=0xC0A,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Cell Voltage Difference",
        key="bms_cell_voltage_difference_solaxlv",
        value_function=value_function_battery_voltage_cell_difference,
        depends_on=["bms_cell_voltage_high_solaxlv", "bms_cell_voltage_low_solaxlv"],
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        rounding=2,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # SC_Li Specific
    SolaXModbusSensorEntityDescription(
        name="BMS Cell Voltage High",
        key="bms_cell_voltage_high_scli",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xC01,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SC_LI,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Cell Voltage Low",
        key="bms_cell_voltage_low_scli",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=0xC04,
        scan_group=SCAN_GROUP_DEFAULT,
        register_type=REG_INPUT,
        scale=0.1,
        rounding=1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SC_LI,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Battery SoC",
        key="bms_soc_scli",
        native_unit_of_measurement=PERCENTAGE,
        register=0xC05,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SC_LI,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Battery Temp",
        key="bms_battery_temp_scli",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xC09,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SC_LI,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="BMS Cell Voltage Difference",
        key="bms_cell_voltage_difference_scli",
        value_function=value_function_battery_voltage_cell_difference,
        depends_on=["bms_cell_voltage_high_scli", "bms_cell_voltage_low_scli"],
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID,
        active_when=ACTIVE_WHEN_BMS_SOLAX_LV,
        rounding=2,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    #####
    #
    # Computed
    #
    #####
    SolaXModbusSensorEntityDescription(
        name="Battery Capacity",
        key="battery_capacity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_battery_capacity,
        external_override="external_battery_capacity",
        depends_on=["bms_comm_state"],
        optional_depends_on=["battery_capacity_raw", "bms_soc_solaxlv", "bms_soc_scli"],
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Grid Feed-in Power",
        key="measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_function=value_function_measured_power,
        external_override="external_measured_power",
        allowedtypes=AC | HYBRID,
        depends_on=["meter_measured_power"],
        icon="mdi:home-export-outline",
    ),
    SolaXModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        value_function=value_function_pv_power_total,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        depends_on=[f"pv_power_{index}" for index in range(1, MAX_PVSTRINGS + 1)],
        allowedtypes=HYBRID,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="House Load",
        key="house_load",
        external_override="external_house_load",
        value_function=value_function_house_load,
        depends_on=["inverter_power", "measured_power"],
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=AC | HYBRID,
        icon="mdi:home-lightning-bolt",
    ),
]

TIME_TYPES = [
    SolaXModbusTimeEntityDescription(
        name="Charge 1 Start",
        key="charge_1_start",
        register=0x2580,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 1 Stop",
        key="charge_1_stop",
        register=0x2581,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 1 Start",
        key="discharge_1_start",
        register=0x2582,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 1 Stop",
        key="discharge_1_stop",
        register=0x2583,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 2 Start",
        key="charge_2_start",
        register=0x2584,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 2 Stop",
        key="charge_2_stop",
        register=0x2585,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 2 Start",
        key="discharge_2_start",
        register=0x2586,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 2 Stop",
        key="discharge_2_stop",
        register=0x2587,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 3 Start",
        key="charge_3_start",
        register=0x2588,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 3 Stop",
        key="charge_3_stop",
        register=0x2589,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 3 Start",
        key="discharge_3_start",
        register=0x258A,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 3 Stop",
        key="discharge_3_stop",
        register=0x258B,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID,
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
        if seriesnumber.startswith(("HL1030", "HL1037", "HL1040", "HL1050", "HL1060")):
            invertertype = HYBRID | GEN | X1  # X1-Hybrid-LV 3-6kW
            self.inverter_model = f"X1-Hybrid-LV {seriesnumber[4:5]}.{seriesnumber[5:6]}kW"
        elif seriesnumber.startswith("10J080"):
            invertertype = HYBRID | GEN2 | X1  # X1-Lite-LV 8kW
            self.inverter_model = f"X1-Lite-LV {seriesnumber[4:5]}.{seriesnumber[5:6]}kW"
        else:
            invertertype = 0
            _LOGGER.error("unrecognized inverter type - serial number : %s", seriesnumber)

        hub.inverter_model = self.inverter_model if invertertype > 0 else None
        hub._has_local_inverter_model = True

        if invertertype > 0:
            read_eps = configdict.get(CONF_READ_EPS, DEFAULT_READ_EPS)
            if read_eps:
                invertertype = invertertype | EPS

        return invertertype

    def matchInverterWithMask(
        self, inverterspec: int, entitymask: int, serialnumber: str = "not relevant", blacklist: list[str] | None = None
    ) -> bool:
        # returns true if the entity needs to be created for an inverter
        genmatch = ((inverterspec & entitymask & ALL_GEN_GROUP) != 0) or (entitymask & ALL_GEN_GROUP == 0)
        xmatch = ((inverterspec & entitymask & ALL_X_GROUP) != 0) or (entitymask & ALL_X_GROUP == 0)
        hybmatch = ((inverterspec & entitymask & ALL_TYPE_GROUP) != 0) or (entitymask & ALL_TYPE_GROUP == 0)
        epsmatch = ((inverterspec & entitymask & ALL_EPS_GROUP) != 0) or (entitymask & ALL_EPS_GROUP == 0)
        mpptmatch = ((inverterspec & entitymask & ALL_MPPT_GROUP) != 0) or (entitymask & ALL_MPPT_GROUP == 0)
        blacklisted = False
        if blacklist:
            for start in blacklist:
                if serialnumber.startswith(start):
                    blacklisted = True
        return (genmatch and xmatch and hybmatch and epsmatch and mpptmatch) and not blacklisted

    def getSoftwareVersion(self, new_data: dict[str, Any]) -> str | None:
        return new_data.get("software_version", None)

    def getHardwareVersion(self, new_data: dict[str, Any]) -> str | None:
        return new_data.get("hardware_version", None)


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
            allowedtypes=AC | HYBRID,
        ),
        # ===== POWER SENSORS =====
        # Grid Power
        EnergyDashboardSensorMapping(
            source_key="measured_power",
            target_key="grid_power",
            name="Grid Power",
            invert=True,
            icon="mdi:transmission-tower",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Solar Power
        EnergyDashboardSensorMapping(
            source_key="pv_power_total",
            target_key="solar_power",
            name="Solar Power",
            allowedtypes=HYBRID,
        ),
        # PV Variant Power (per string)
        EnergyDashboardSensorMapping(
            source_key="pv_power_{n}",
            target_key="pv_power_{n}",
            name="PV Power {n}",
            allowedtypes=HYBRID,
        ),
        # Battery Power (GEN2-6 only)
        EnergyDashboardSensorMapping(
            source_key="battery_power_charge",
            target_key="battery_power",
            name="Battery Power",
            invert=True,
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Home Consumption Power
        EnergyDashboardSensorMapping(
            source_key="house_load",
            target_key="home_consumption_power",
            name="Home Consumption Power",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Grid to Battery Power (derived from inverter power)
        EnergyDashboardSensorMapping(
            source_key="inverter_power",
            target_key="grid_to_battery_power",
            name="Grid to Battery Power",
            filter_function=lambda v: max(0 - v, 0),
            icon="mdi:transmission-tower-export",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # ===== ENERGY SENSORS =====
        # PV Variant Energy (per string, Riemann sum)
        EnergyDashboardSensorMapping(
            source_key="pv_power_{n}",
            target_key="pv_energy_{n}",
            name="PV Energy {n}",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            allowedtypes=HYBRID,
        ),
        # Grid Import Energy
        EnergyDashboardSensorMapping(
            source_key="today_s_import_energy",
            target_key="grid_energy_import",
            name="Grid Import Energy",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Grid Export Energy
        EnergyDashboardSensorMapping(
            source_key="today_s_export_energy",
            target_key="grid_energy_export",
            name="Grid Export Energy",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Home Consumption Energy (Riemann sum)
        EnergyDashboardSensorMapping(
            source_key="house_load",
            target_key="home_consumption_energy",
            name="Home Consumption Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Battery Charge Energy
        EnergyDashboardSensorMapping(
            source_key="battery_input_energy_today",
            target_key="battery_energy_charge",
            name="Battery Charge Energy",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Battery Discharge Energy
        EnergyDashboardSensorMapping(
            source_key="battery_output_energy_today",
            target_key="battery_energy_discharge",
            name="Battery Discharge Energy",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Grid to Battery Energy (per inverter, aggregate in parallel)
        EnergyDashboardSensorMapping(
            source_key="inverter_power",
            target_key="grid_to_battery_energy",
            name="Grid to Battery Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
            icon="mdi:transmission-tower-import",
            allowedtypes=ALL_GEN_GROUP,
        ),
        # Solar Production Energy (AC and Hybrid GEN2-6 today)
        # Aggregate energy totals across Primary + Secondary in parallel mode.
        EnergyDashboardSensorMapping(
            source_key="today_s_solar_energy",
            target_key="solar_energy_production",
            name="Solar Production Energy",
            allowedtypes=HYBRID,
        ),
    ],
)

EXTERNAL_SOURCE_TYPES: dict[str, UnitOfPower | Literal["%"] | None] = {
    "house_load": UnitOfPower.WATT,
    "measured_power": UnitOfPower.WATT,
    "battery_capacity": PERCENTAGE,
}

plugin_instance = solax_lv_plugin(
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
    order32="big",
    auto_block_ignore_readerror=True,
    default_holding_scangroup=SCAN_GROUP_MEDIUM,
    default_input_scangroup=SCAN_GROUP_AUTO,  # SCAN_GROUP_MEDIUM for slow changing units like temperature, kWh, ...
    auto_default_scangroup=SCAN_GROUP_FAST,
    auto_slow_scangroup=SCAN_GROUP_MEDIUM,
)
