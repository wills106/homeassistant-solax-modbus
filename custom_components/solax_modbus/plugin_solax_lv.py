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
    WRITE_MULTI_MODBUS,
    BaseModbusButtonEntityDescription,
    BaseModbusNumberEntityDescription,
    BaseModbusSelectEntityDescription,
    BaseModbusSensorEntityDescription,
    BaseModbusSwitchEntityDescription,
    BaseModbusTimeEntityDescription,
    UnitOfReactivePower,
    plugin_base,
    scale_function_clamp_positive,
    value_function_pv_power_total,
    value_function_rtc_bytes,
    value_function_sofartime,
    value_function_sync_rtc_ymd,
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

    - PM U32 sensors: detect 0xFFFFFF00 overflow pattern and use last known value.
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

    return value


# ======================= end of bitmask handling code =============================================

SENSOR_TYPES: Sequence["SolaXModbusSensorEntityDescription"] = []

# ====================== find inverter type and details ===========================================


async def async_read_serialnr(hub: Any, address: int) -> str | None:
    res = None
    inverter_data = None
    try:
        inverter_data = await hub.async_read_input_registers(unit=hub._modbus_addr, address=address, count=7)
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
    return float(datadict.get("cell_voltage_high", 0)) - float(datadict.get("cell_voltage_low", 0))


# ================================= Button Declarations ============================================================

BUTTON_TYPES: Sequence["SolaxModbusButtonEntityDescription"] = [
    SolaxModbusButtonEntityDescription(
        name="Sync RTC",
        key="sync_rtc",
        register=0x2280,
        allowedtypes=AC | HYBRID,
        write_method=WRITE_MULTI_MODBUS,
        icon="mdi:home-clock",
        value_function=value_function_sync_rtc_ymd,
    ),
]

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
        name="RTC",
        key="rtc",
        register=0x2280,
        register_data_type=REGISTER_WORDS,
        wordcount=3,
        scale=value_function_rtc_bytes,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_registry_enabled_default=False,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock",
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 1 Start",
        key="charge_1_start",
        register=0x2580,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 1 Stop",
        key="charge_1_stop",
        register=0x2581,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 1 Start",
        key="discharge_1_start",
        register=0x2582,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 1 Stop",
        key="discharge_1_stop",
        register=0x2583,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 2 Start",
        key="charge_2_start",
        register=0x2584,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 2 Stop",
        key="charge_2_stop",
        register=0x2585,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 2 Start",
        key="discharge_2_start",
        register=0x2586,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 2 Stop",
        key="discharge_2_stop",
        register=0x2587,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 3 Start",
        key="charge_3_start",
        register=0x2580,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Charge 3 Stop",
        key="charge_3_stop",
        register=0x2581,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 3 Start",
        key="discharge_3_start",
        register=0x2582,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
        internal=True,
    ),
    SolaXModbusSensorEntityDescription(
        name="Discharge 3 Stop",
        key="discharge_3_stop",
        register=0x2583,
        scale=value_function_sofartime,
        allowedtypes=AC | HYBRID | GEN2,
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
        order32="big",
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
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x242,
        scale=0.1,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Count",
        key="mppt_count",
        register=0x0280,
        register_type=REG_INPUT,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolaXModbusSensorEntityDescription(
        name="MPPT Enabled",
        key="mppt",
        register=0x0281,
        allowedtypes=HYBRID,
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
        name="PV Power Raw Total",
        key="pv_power_raw_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x506,  # ??? Should be 508 according to excel sheet
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        scale=scale_function_clamp_positive,
        allowedtypes=HYBRID,
        icon="mdi:solar-power-variant",
    ),
    SolaXModbusSensorEntityDescription(
        name="Measured Power",
        key="measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=0x550,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S32,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Type",
        key="battery_type",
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
        name="Battery Capacity",
        key="battery_capacity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        register=0xC04,
        scale=0.1,
        register_type=REG_INPUT,
        allowedtypes=AC | HYBRID,
    ),
    SolaXModbusSensorEntityDescription(
        name="Battery Temp High",
        key="battery_temp_high",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        register=0xC07,
        register_type=REG_INPUT,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=AC | HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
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
        rounding=2,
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
        rounding=2,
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
        rounding=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    #####
    #
    # Computed
    #
    #####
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
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 1 Stop",
        key="charge_1_stop",
        register=0x2581,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 1 Start",
        key="discharge_1_start",
        register=0x2582,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 1 Stop",
        key="discharge_1_stop",
        register=0x2583,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 2 Start",
        key="charge_2_start",
        register=0x2584,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 2 Stop",
        key="charge_2_stop",
        register=0x2585,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 2 Start",
        key="discharge_2_start",
        register=0x2586,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 2 Stop",
        key="discharge_2_stop",
        register=0x2587,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 3 Start",
        key="charge_3_start",
        register=0x2580,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Charge 3 Stop",
        key="charge_3_stop",
        register=0x2581,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-end",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 3 Start",
        key="discharge_3_start",
        register=0x2582,
        option_dict=TIME_OPTIONS_GEN4,
        allowedtypes=AC | HYBRID | GEN2,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:clock-start",
    ),
    SolaXModbusTimeEntityDescription(
        name="Discharge 3 Stop",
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

plugin_instance = solax_lv_plugin(
    plugin_name="SolaX",
    plugin_manufacturer="SolaX Power",
    SENSOR_TYPES=SENSOR_TYPES_MAIN,
    NUMBER_TYPES=NUMBER_TYPES,
    BUTTON_TYPES=BUTTON_TYPES,
    SELECT_TYPES=SELECT_TYPES,
    SWITCH_TYPES=SWITCH_TYPES,
    TIME_TYPES=TIME_TYPES,
    ENERGY_DASHBOARD_MAPPING=ENERGY_DASHBOARD_MAPPING,
    block_size=100,
    order32="big",
    auto_block_ignore_readerror=True,
    default_holding_scangroup=SCAN_GROUP_MEDIUM,
    default_input_scangroup=SCAN_GROUP_AUTO,  # SCAN_GROUP_MEDIUM for slow changing units like temperature, kWh, ...
    auto_default_scangroup=SCAN_GROUP_FAST,
    auto_slow_scangroup=SCAN_GROUP_MEDIUM,
)
