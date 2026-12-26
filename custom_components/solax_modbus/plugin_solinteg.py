import logging
from dataclasses import dataclass, field, replace
from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberMode
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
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
    DEFAULT_READ_DCB,
    DEFAULT_READ_EPS,
    REG_HOLDING,
    REGISTER_S16,
    REGISTER_S32,
    REGISTER_STR,
    REGISTER_U16,
    REGISTER_U32,
    REGISTER_WORDS,
    SCAN_GROUP_FAST,
    SCAN_GROUP_MEDIUM,
    SLEEPMODE_LASTAWAKE,
    BaseModbusButtonEntityDescription,
    BaseModbusNumberEntityDescription,
    BaseModbusSelectEntityDescription,
    BaseModbusSensorEntityDescription,
    plugin_base,
)

from .pymodbus_compat import DataType, convert_from_registers

_LOGGER = logging.getLogger(__name__)

"""
  Gabriel C.
  Plugin for Solinteg inverter, using ModbusTCP
  Also works for identical devices: M-TEC Energy Butler, Wattsonic
  Most basic functionality implemented
"""

""" ============================================================================================
bitmasks  definitions to characterize inverters, ogranized by group
these bitmasks are used in entitydeclarations to determine to which inverters the entity applies
within a group, the bits in an entitydeclaration will be interpreted as OR
between groups, an AND condition is applied, so all gruoups must match.
An empty group (group without active flags) evaluates to True.
example: GEN3 | GEN4 | X1 | X3 | EPS
means:  any inverter of type (GEN3 or GEN4) and (X1 or X3) and (EPS)
An entity can be declared multiple times (with different bitmasks) if the parameters are different for each inverter type
"""

GEN = 0x0001  # base generation for MIC, PV, AC
GEN2 = 0x0002
ALL_GEN_GROUP = GEN2

X1 = 0x0100
X3 = 0x0200
ALL_X_GROUP = X1 | X3

PV = 0x0400  # Needs further work on PV Only Inverters
AC = 0x0800
HYBRID = 0x1000
MIC = 0x2000
ALL_TYPE_GROUP = PV | AC | HYBRID | MIC

EPS = 0x8000
ALL_EPS_GROUP = EPS

DCB = 0x10000  # dry contact box - gen4
ALL_DCB_GROUP = DCB

# parallel mode
PM = 0x20000
ALL_PM_GROUP = PM

# 1 is minimum
MPPT2 = 0x40000
MPPT4 = 0x80000
MPPT6 = 0x100000
ALL_MPPT = MPPT2 | MPPT4 | MPPT6

# ALLDEFAULT = 0 # should be equivalent to HYBRID | AC | GEN2 | GEN3 | GEN4 | X1 | X3
ALLDEFAULT = 0  # HYBRID | AC | ALL_X_GROUP

SCAN_GROUP_MPPT = SCAN_GROUP_MEDIUM

_simple_switch = {0: "off", 1: "on"}

# ======================= end of bitmask handling code =============================================

# ====================== find inverter type and details ===========================================


async def async_read_serialnr(hub: Any, address: int = 10000, count: int = 8, swapbytes: bool = False) -> str | None:
    res = None
    try:
        inverter_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=address, count=count, skip_recovery_holdoff=True)
        if inverter_data is not None and not inverter_data.isError():
            raw = convert_from_registers(inverter_data.registers[0:count], DataType.STRING, "big")  # type: ignore[attr-defined]  # DataType enum dynamic
            res = raw.decode("ascii", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
            if swapbytes:
                ba = bytearray(res, "ascii")  # convert to bytearray for swapping
                ba[0::2], ba[1::2] = ba[1::2], ba[0::2]  # swap bytes ourselves - due to bug in Endian.Little ?
                res = str(ba, "ascii")  # convert back to string
            hub._seriesnumber = res
    except Exception:
        _LOGGER.warning("%s: attempt to read serialnumber failed at 0x%x", hub.name, address, exc_info=True)
    if not res:
        _LOGGER.warning("%s: reading serial number from address 0x%x failed; other address may succeed", hub.name, address)
    _LOGGER.info("Read %s 0x%x serial number: %s, swapped: %s", hub.name, address, res, swapbytes)
    return res


async def async_read_model(hub: Any, address: int = 10008) -> int | None:
    res = None
    try:
        inverter_data = await hub.async_read_holding_registers(unit=hub._modbus_addr, address=address, count=1)
        if inverter_data is not None and not inverter_data.isError():
            res = convert_from_registers(inverter_data.registers[0:1], DataType.UINT16, "big")  # type: ignore[attr-defined]  # DataType enum dynamic
            hub._invertertype = res
    except Exception:
        _LOGGER.warning("%s: attempt to read model failed at 0x%x", hub.name, address, exc_info=True)
    _LOGGER.info("Read %s 0x%x model: %s", hub.name, address, res)
    return res


# ====================================== Computed value functions  =================================================


def _bytes_str(b_array: list[int]) -> str:
    return ".".join(str(x) for x in b_array)


def _model_str(val: int) -> str:
    # Mapping based on Solinteg documentation in issue #2158 and the confirmed models in #2416 and #2607.
    d: dict[int, list[str] | dict[int, str]] = {
        30: [
            "MHT-4K-25",
            "MHT-5K-25",
            "MHT-6K-25",
            "MHT-8K-25",
            "MHT-10K-25",
            "MHT-12K-25",
            "MHT-10K-40",
            "MHT-12K-40",
            "MHT-15K-40",
            "MHT-20K-40",
        ],
        31: [
            "MHS-3K-30D",
            "MHS-3.6K-30D",
            "MHS-4.2K-30D",
            "MHS-4.6K-30D",
            "MHS-5K-30D",
            "MHS-6K-30D",
            "MHS-7K-30D",
            "MHS-8K-30D",
            "MHS-3K-30S",
            "MHS-3.6K-30S",
        ],
        32: [
            "MHT-25K-100",
            "MHT-30K-100",
            "MHT-36K-100",
            "MHT-40K-100",
            "MHT-50K-100",
        ],
        40: [
            "M2HT-3K-30",
            "M2HT-3.6K-30",
            "M2HT-4.2K-30",
            "M2HT-4.6K-30",
            "M2HT-5K-30",
            "M2HT-6K-30",
        ],
        41: [
            "M2HT-25K-150",
            "M2HT-29.9K-150",
            "M2HT-30K-150",
            "M2HT-40K-150",
            "M2HT-50K-150",
        ],
        42: {3: "M2HT-10K-30"},
        43: [
            "M2HT-75K-300",
            "M2HT-80K-300",
            "M2HT-99K-300",
            "M2HT-100K-300",
            "M2HT-110K-300",
            "M2HT-125K-300",
        ],
        44: {9: "M2HT-30K-80"},
    }
    try:
        bh, bl = val // 256, val % 256
        return d[bh][bl]
    except Exception:
        return "unknown"


def _flag_list(v: int, flags: list[str], empty: str = "") -> str:
    # v int, flags array of bit/string, empty string
    ret = []
    n = len(flags)
    for i in range(0, n):
        if v == 0:
            break
        if v & 1:
            ret.append(flags[i])
        v = v >> 1
    if v > 0:  # unknown flags?
        ret.append("unk:0x" + format(v << n, "x"))
    return empty if not ret else ",".join(ret)


def _fn_flags(flags: list[str], empty: str = "") -> Any:
    return lambda v, *a: _flag_list(v, flags, empty)


def _fn_simple_hex(v: int, descr: Any, dd: dict[str, Any]) -> str:
    return f"0x{v:x}"


def _fw_str(wa: Any, *a: Any) -> str:
    ba = [b for w in wa for b in w.to_bytes(2)]
    return f"V{_bytes_str(ba[0:4])}-{_bytes_str(ba[4:8])}"


_mppt_dd = {0: "off", 0x7FFF: "on"}  # dict uses 16 bit signed!?, 0xffff not possible
_mppt_mask = 0xFF  # max 8 mppts
_mppt_list = ["mppt1", "mppt2", "mppt3", "mppt4", "mppt5", "mppt6", "mppt7", "mppt8"]


def _fn_mppt_mask_ex(v: int, _mask: int) -> str | int:
    return "off" if v == 0 else "on" if v & _mask == _mask else _flag_list(v, _mppt_list, str(v))


def _fn_mppt_mask(v: int, descr: Any, dd: dict[str, Any]) -> str | int:
    return _fn_mppt_mask_ex(v, _mppt_mask)


_nan = float("NaN")


def value_function_house_total_load(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float | None:
    v = datadict.get("inverter_load", _nan) - datadict.get("measured_power", _nan)
    return None if v != v else v  # test nan


def value_function_house_normal_load(initval: int, descr: Any, datadict: dict[str, Any]) -> int | float | None:
    v = datadict.get("inverter_load", _nan) - datadict.get("measured_power", _nan) - datadict.get("backup_power", _nan)
    return None if v != v else v  # test nan


# =================================================================================================


# gc: set defaults; not all classes have all fields...
@dataclass(kw_only=True, frozen=True)
class SolintegModbusButtonEntityDescription(BaseModbusButtonEntityDescription):
    """Button entity description for Solinteg devices."""

    allowedtypes: int = field(default=ALLDEFAULT)


@dataclass(kw_only=True, frozen=True)
class SolintegModbusNumberEntityDescription(BaseModbusNumberEntityDescription):
    """Number entity description for Solinteg devices."""

    allowedtypes: int = field(default=ALLDEFAULT)
    register_data_type: str = field(default=REGISTER_U16)


@dataclass(kw_only=True, frozen=True)
class SolintegModbusSelectEntityDescription(BaseModbusSelectEntityDescription):
    """Select entity description for Solinteg devices."""

    allowedtypes: int = field(default=ALLDEFAULT)
    register_data_type: str = field(default=REGISTER_U16)

    @property
    def should_poll(self) -> bool:
        return True


@dataclass(kw_only=True, frozen=True)
class SolintegModbusSensorEntityDescription(BaseModbusSensorEntityDescription):
    """A class that describes Solinteg Modbus sensor entities."""

    allowedtypes: int = field(default=ALLDEFAULT)
    sleepmode: int = field(default=SLEEPMODE_LASTAWAKE)
    register_type: int = field(default=REG_HOLDING)
    register_data_type: str = field(default=REGISTER_U16)


# ================================= Button Declarations ============================================================

BUTTON_TYPES = [
    # on off commands, reg 25008
    SolintegModbusButtonEntityDescription(
        name="Stop Soft(Backup on)",
        key="control_cmd_stop",
        register=25008,
        icon="mdi:stop",
        command=0x100,
    ),
    SolintegModbusButtonEntityDescription(
        name="Stop Full",
        key="control_cmd_stop_full",
        register=25008,
        icon="mdi:alert-box",
        command=0x404,
    ),
    SolintegModbusButtonEntityDescription(
        name="Start",
        key="control_cmd_start",
        register=25008,
        icon="mdi:play",
        command=0x101,
    ),
    SolintegModbusButtonEntityDescription(
        name="Restart",
        key="control_cmd_restart",
        register=25009,
        icon="mdi:restart",
        command=1,
    ),
    SolintegModbusButtonEntityDescription(
        name="Off-grid",
        key="control_offgrid_on",
        register=50200,
        icon="mdi:stop",
        command=1,
    ),
    SolintegModbusButtonEntityDescription(
        name="On-grid",
        key="control_offgrid_off",
        register=50200,
        icon="mdi:play",
        command=0,
    ),
]

# ================================= Number Declarations ============================================================

MAX_CURRENTS: list[tuple[str, int | float]] = [
    ("110C", 25),  # 10kW HV
]

NUMBER_TYPES = [
    ###
    #
    # Data only number types
    #
    ###
    ###
    #
    #  Normal number types
    #
    ###
    SolintegModbusNumberEntityDescription(
        name="EMS ACCtrl Total AC Power Scheduling",
        key="ems_acctrl_total_power",
        register=50203,
        register_data_type=REGISTER_S16,
        fmt="f",
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        native_min_value=-200,
        native_max_value=200,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:transmission-tower",
    ),
    SolintegModbusNumberEntityDescription(
        name="EMS ACCtrl Phase A Power Scheduling",
        key="ems_acctrl_phase_a_power",
        register=50204,
        register_data_type=REGISTER_S16,
        fmt="f",
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        native_min_value=-200,
        native_max_value=200,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID,
        icon="mdi:transmission-tower",
    ),
    SolintegModbusNumberEntityDescription(
        name="EMS ACCtrl Phase B Power Scheduling",
        key="ems_acctrl_phase_b_power",
        register=50205,
        register_data_type=REGISTER_S16,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        fmt="f",
        native_min_value=-200,
        native_max_value=200,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID,
        icon="mdi:transmission-tower",
    ),
    SolintegModbusNumberEntityDescription(
        name="EMS ACCtrl Phase C Power Scheduling",
        key="ems_acctrl_phase_c_power",
        register=50206,
        register_data_type=REGISTER_S16,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        fmt="f",
        native_min_value=-200,
        native_max_value=200,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID,
        icon="mdi:transmission-tower",
    ),
    SolintegModbusNumberEntityDescription(
        name="EMS BattCtrl Charge Discharge Power Target",
        key="battery_charge_discharge_power_target",
        register=50207,
        register_data_type=REGISTER_S16,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        fmt="f",
        native_min_value=-200,
        native_max_value=200,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-arrow-up-down",
    ),
    SolintegModbusNumberEntityDescription(
        name="EMS BattCtrl Max Grid Export",
        key="ems_battctrl_max_ac_power_limit",
        register=50208,
        register_data_type=REGISTER_S16,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        fmt="f",
        native_min_value=0,
        native_max_value=200,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:current-ac",
    ),
    SolintegModbusNumberEntityDescription(
        name="EMS BattCtrl Max Grid Import",
        key="ems_battctrl_min_ac_power_limit",
        register=50209,
        register_data_type=REGISTER_S16,
        scale=0.01,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        fmt="f",
        native_min_value=-200,
        native_max_value=0,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:current-ac",
    ),
    SolintegModbusNumberEntityDescription(
        name="Battery SOC Min On Grid",
        key="battery_soc_min_ongrid",
        register=52503,
        fmt="i",
        native_min_value=5,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolintegModbusNumberEntityDescription(
        name="Battery SOC Min Off Grid",
        key="battery_soc_min_offgrid",
        register=52505,
        fmt="i",
        native_min_value=5,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolintegModbusNumberEntityDescription(
        name="Battery Charge Current Limit",
        key="battery_charge_current_limit",
        register=52601,
        fmt="i",
        native_min_value=0,
        native_max_value=200,
        native_step=0.1,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolintegModbusNumberEntityDescription(
        name="Battery Discharge Current Limit",
        key="battery_discharge_current_limit",
        register=52603,
        fmt="i",
        native_min_value=0,
        native_max_value=200,
        native_step=0.1,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolintegModbusNumberEntityDescription(
        name="Export Limit",
        key="export_limit_value",
        register=25103,
        fmt="i",
        native_min_value=-100,
        native_max_value=500,
        native_step=0.1,
        register_data_type=REGISTER_S16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:export",
    ),
    SolintegModbusNumberEntityDescription(
        name="Import Limit",
        key="import_limit_value",
        register=50009,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=0.1,
        register_data_type=REGISTER_U16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:import",
    ),
    # Additional settings available on recent Solinteg firmware versions. These
    # registers are not included in the current public Modbus register table.
    SolintegModbusNumberEntityDescription(
        name="Peak Shaving Max Grid Import Power",
        key="peak_shaving_max_grid_import_power",
        register=50016,
        fmt="i",
        native_min_value=0,
        native_max_value=200,
        native_step=0.1,
        register_data_type=REGISTER_U16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:transmission-tower-import",
    ),
    SolintegModbusNumberEntityDescription(
        name="Peak Shaving Minimum SOC",
        key="peak_shaving_minimum_soc",
        register=50017,
        fmt="i",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        register_data_type=REGISTER_U16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-charging-low",
    ),
    SolintegModbusNumberEntityDescription(
        name="Peak Shaving Battery Max Grid Charge",
        key="peak_shaving_battery_max_grid_charge",
        register=50018,
        fmt="i",
        native_min_value=0,
        native_max_value=200,
        native_step=0.1,
        register_data_type=REGISTER_U16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolintegModbusNumberEntityDescription(
        name="Maximum Battery Charge Power",
        key="maximum_battery_charge_power",
        register=50020,
        fmt="i",
        native_min_value=0,
        native_max_value=200,
        native_step=0.1,
        register_data_type=REGISTER_U16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-arrow-up",
    ),
    SolintegModbusNumberEntityDescription(
        name="Maximum Battery Discharge Power",
        key="maximum_battery_discharge_power",
        register=50021,
        fmt="i",
        native_min_value=0,
        native_max_value=200,
        native_step=0.1,
        register_data_type=REGISTER_U16,
        mode=NumberMode.BOX,
        scale=0.1,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-arrow-down",
    ),
    SolintegModbusNumberEntityDescription(
        name="Charge Cutoff SOC",
        key="charge_cutoff_soc",
        register=52506,
        fmt="i",
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        read_scale=0.1,
        scale=1,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:battery-arrow-up",
    ),
]

# ================================= Select Declarations ============================================================

SELECT_TYPES = [
    SolintegModbusSelectEntityDescription(
        name="Battery SOC Reset",
        key="battery_soc_reset",
        register=21001,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:battery-sync",
    ),
    SolintegModbusSelectEntityDescription(
        name="Working Mode",
        key="working_mode",
        register=50000,
        option_dict={
            0x101: "General",
            0x102: "Economic",
            0x103: "UPS",
            0x104: "PeakShift",
            0x105: "Feed-In",
            0x200: "Off-Grid",
            0x301: "EMS ACCtrl",
            0x302: "EMS General",
            0x303: "EMS BattCtrl",
            0x304: "EMS Off-Grid",
            0x400: "ToU",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:dip-switch",
    ),
    SolintegModbusSelectEntityDescription(
        name="EMS ACCtrl AC Power Scheduling Mode",
        key="ems_acctrl_mode",
        register=50202,
        option_dict={
            0: "Off",
            1: "Total Power Setting",
            2: "Power Setting on each Phase",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:calendar-clock",
    ),
    SolintegModbusSelectEntityDescription(
        name="EMS BattCtrl Priority of Power Output",
        key="ems_battctrl_priority_power_output",
        register=50210,
        option_dict={
            0: "PV",
            1: "Battery",
        },
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:priority-high",
    ),
    SolintegModbusSelectEntityDescription(
        name="UPS Function",
        key="ups_function",
        register=50001,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:power-plug-battery-outline",
    ),
    SolintegModbusSelectEntityDescription(
        name="Grid Unbalanced Output",
        key="grid_unbalanced_output",
        register=50006,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:scale-unbalanced",
    ),
    SolintegModbusSelectEntityDescription(
        name="Export Limit Switch",
        key="export_limit_switch",
        register=25100,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:export",
    ),
    SolintegModbusSelectEntityDescription(
        name="Import Limit Switch",
        key="import_limit_switch",
        register=50007,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:scale-unbalanced",
    ),
    SolintegModbusSelectEntityDescription(
        name="Peak Shaving Switch",
        key="peak_shaving_switch",
        register=50022,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:dip-switch",
    ),
    SolintegModbusSelectEntityDescription(
        name="Battery SOC Protection On Grid",
        key="battery_soc_prot_ongrid",
        register=52502,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:dip-switch",
    ),
    SolintegModbusSelectEntityDescription(
        name="Battery SOC Protection Off Grid",
        key="battery_soc_prot_offgrid",
        register=52504,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:dip-switch",
    ),
    SolintegModbusSelectEntityDescription(
        name="Shadow Scan",
        key="shadow_scan",
        register=25020,
        option_dict=_mppt_dd,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:box-shadow",
    ),
    SolintegModbusSelectEntityDescription(
        name="Battery Protection Relax",
        key="battery_soc_prot_relax",
        register=50012,
        option_dict=_simple_switch,
        entity_category=EntityCategory.CONFIG,
        allowedtypes=HYBRID,
        icon="mdi:dip-switch",
    ),
]

# ================================= Sensor Declarations ============================================================

SENSOR_TYPES: list[SolintegModbusSensorEntityDescription] = [
    SolintegModbusSensorEntityDescription(
        name="Firmware",
        key="software_version",
        register=10011,
        # both values
        # unit = REGISTER_U32,
        register_data_type=REGISTER_WORDS,
        wordcount=4,
        scale=_fw_str,  # v is array of words
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:information",
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Status",
        key="inverter_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        register=10105,
        scan_group=SCAN_GROUP_MEDIUM,
        scale={
            0: "Waiting",
            1: "Self checking",
            2: "On Grid generating",
            3: "Fault",
            4: "Firmware upgrade",
            5: "Off Grid generating",
        },
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Operation Flags",
        key="operation_flags",
        entity_category=EntityCategory.DIAGNOSTIC,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10110,
        register_data_type=REGISTER_U32,
        scale=_fn_flags(
            [
                "WorkMode Abn.",
                "Emergency Stop",
                "DC Abn.",
                "Mains Abn.",
                "OffGrid Dis.",
                "Batt. Abn.",
                "Cmd Stop",
                "SocLow&NoPV",
                "ComErr Slave",
                "Meter Abn.",
                "Bypass Wait",
                "NPD Standby",
                "Generator Abn.",
                "S14 Undefined",
                "OffGrid",
                "NPD Clearing",
                "Cmd PLim",
                "OFreq PLim",
                "OTemp PLim",
                "OCurr PLim",
                "Reactive PLim",
                "Exp PLim",
                "Slow Loading",
                "OVolt PLim",
                "System PLim",
                "EMS CmdLim",
                "S27 Undefined",
                "S28 Undefined",
                "S29 Undefined",
                "S30 Undefined",
                "S31 Undefined",
                "PV PLim",
            ]
        ),
    ),
    SolintegModbusSensorEntityDescription(
        name="Fault Flags1",
        key="fault_flags1",
        entity_category=EntityCategory.DIAGNOSTIC,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10112,
        register_data_type=REGISTER_U32,
        # scale=_fn_simple_hex,
        scale=_fn_flags(
            [
                "Mains Lost",
                "Grid Voltage Fault",
                "Grid Frequency Fault",
                "DCI Fault",
                "ISO Over Limitation",
                "GFCI Fault",
                "PV Over Voltage",
                "Bus Voltage Fault",
                "Inverter OverTemperature",
            ]
        ),
    ),
    SolintegModbusSensorEntityDescription(
        name="Fault Flags2",
        key="fault_flags2",
        entity_category=EntityCategory.DIAGNOSTIC,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10114,
        register_data_type=REGISTER_U32,
        scale=_fn_flags(
            [
                "",
                "SPI Fault",
                "E2 Fault",
                "GFCI Device Fault",
                "AC Transducer Fault",
                "Relay Check Fail",
                "Internal Fan Fault",
                "External Fan Fault",
            ]
        ),
    ),
    SolintegModbusSensorEntityDescription(
        name="Fault Flags3",
        key="fault_flags3",
        entity_category=EntityCategory.DIAGNOSTIC,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10120,
        register_data_type=REGISTER_U32,
        scale=_fn_flags(
            [
                "Bus Hardware Fault",  # ?
                "PV Power Low",
                "Batt.Voltage Fault",
                "BAK Voltage Fault",
                "Bus Voltage Low",
                "Sys Hardware Fault",
                "BAK Over Power",
                "Inverter Over Voltage",
                "Inverter Over Freq",
                "Inverter Over Current",
                "Phase Order Err",
            ]
        ),
    ),
    SolintegModbusSensorEntityDescription(
        name="Fault ARM Flags1",
        key="fault_arm_flags1",
        entity_category=EntityCategory.DIAGNOSTIC,
        scan_group=SCAN_GROUP_MEDIUM,
        register=18000,
        register_data_type=REGISTER_U32,
        scale=_fn_flags(
            [
                "SCI Fault",
                "FLASH Fault",
                "Meter Comm Fault",
                "BMS Comm Fault",
            ]
        ),
    ),
    SolintegModbusSensorEntityDescription(
        name="Fault ARM Flags2",
        key="fault_arm_flags2",
        entity_category=EntityCategory.DIAGNOSTIC,
        scan_group=SCAN_GROUP_MEDIUM,
        register=18004,
        register_data_type=REGISTER_U32,
        scale=_fn_flags(
            [
                "BMS Comm Fault",
            ]
        ),
    ),
    SolintegModbusSensorEntityDescription(
        name="Energy Generation Total",
        key="energy_generation_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31112,
        scale=0.1,
        register_data_type=REGISTER_U32,
    ),
    SolintegModbusSensorEntityDescription(
        name="Energy AC Generation Total",
        key="energy_ac_generation_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=11020,
        scale=0.1,
        register_data_type=REGISTER_U32,
    ),
    SolintegModbusSensorEntityDescription(
        name="Energy Generation Today",
        key="energy_generation_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31005,
        scale=0.1,
    ),
    SolintegModbusSensorEntityDescription(
        name="Energy AC Generation Today",
        key="energy_ac_generation_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:solar-power",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=11018,
        register_data_type=REGISTER_U32,
        scale=0.1,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inv Temperature Phase-R",
        key="inv_temp_r",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=11032,
        scale=0.1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inv.Temperature Phase-S",
        key="inv_temp_s",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=11033,
        scale=0.1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inv.Temperature Phase-T",
        key="inv_temp_t",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=11034,
        scale=0.1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inv.Temperature Radiator",
        key="inv_temperature_rad",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=11035,
        scale=0.1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Voltage 1",
        key="pv_voltage_1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        register=11038,
        # ignore_readerror = True,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Current 1",
        key="pv_current_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=11039,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power 1",
        key="pv_power_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=11062,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Voltage 2",
        key="pv_voltage_2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        allowedtypes=MPPT2 | MPPT4 | MPPT6,
        register=11040,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Current 2",
        key="pv_current_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        allowedtypes=MPPT2 | MPPT4 | MPPT6,
        register=11041,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power 2",
        key="pv_power_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MPPT2 | MPPT4 | MPPT6,
        register=11064,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Voltage 3",
        key="pv_voltage_3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        allowedtypes=MPPT4 | MPPT6,
        register=11042,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Current 3",
        key="pv_current_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        allowedtypes=MPPT4 | MPPT6,
        register=11043,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power 3",
        key="pv_power_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MPPT4 | MPPT6,
        register=11066,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Voltage 4",
        key="pv_voltage_4",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        allowedtypes=MPPT4 | MPPT6,
        register=11044,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Current 4",
        key="pv_current_4",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        allowedtypes=MPPT4 | MPPT6,
        register=11045,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power 4",
        key="pv_power_4",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MPPT4 | MPPT6,
        register=11068,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Voltage 5",
        key="pv_voltage_5",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        allowedtypes=MPPT6,
        register=11046,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Current 5",
        key="pv_current_5",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        allowedtypes=MPPT6,
        register=11047,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power 5",
        key="pv_power_5",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MPPT6,
        register=11070,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Voltage 6",
        key="pv_voltage_6",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        allowedtypes=MPPT6,
        register=11048,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Current 6",
        key="pv_current_6",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        allowedtypes=MPPT6,
        register=11049,
        scale=0.1,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power 6",
        key="pv_power_6",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=MPPT6,
        register=11072,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_MPPT,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="PV Power Total",
        key="pv_power_total",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=11028,
        register_data_type=REGISTER_U32,
        scan_group=SCAN_GROUP_FAST,
        icon="mdi:solar-power-variant",
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Current L1",
        key="grid_current_l1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11010,
        scale=0.1,
        allowedtypes=X1 | X3,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Current L2",
        key="grid_current_l2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11012,
        scale=0.1,
        allowedtypes=X3,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Current L3",
        key="grid_current_l3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11014,
        scale=0.1,
        allowedtypes=X3,
    ),
    SolintegModbusSensorEntityDescription(
        name="AC Power",
        key="inverter_load",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        scan_group=SCAN_GROUP_FAST,
        register=11016,
        register_data_type=REGISTER_S32,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Frequency",
        key="grid_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11015,
        scale=0.01,
        rounding=2,
    ),
    # SolintegModbusSensorEntityDescription(
    # name = "Meter Total Energy",
    # key = "meter_total_activepower",
    # native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR,
    # device_class = SensorDeviceClass.ENERGY,
    # register = 33126,
    # unit = REGISTER_U32,
    # scale = 0.01,
    # rounding = 2,
    # allowedtypes = HYBRID,
    # ),
    SolintegModbusSensorEntityDescription(
        name="Battery Voltage",
        key="battery_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        scan_group=SCAN_GROUP_MEDIUM,
        register=30254,
        scale=0.1,
        allowedtypes=HYBRID,
        icon="mdi:current-dc",
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Current",
        key="battery_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        register=30255,
        register_data_type=REGISTER_S16,
        scale=0.1,
        allowedtypes=HYBRID,
        icon="mdi:current-dc",
        scan_group=SCAN_GROUP_MEDIUM,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Charge Direction",
        key="battery_charge_direction",
        # register = 30256, not needed, take sign from power
        # scale = {0: "discharging", 1: "charging"},
        value_function=lambda v, d, dd: ["discharge", "charge"][dd.get("battery_power", 0) <= 0],
        depends_on=["battery_power"],
        entity_registry_enabled_default=False,
        allowedtypes=HYBRID,
        scan_group=SCAN_GROUP_MEDIUM,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery SOC",
        key="battery_soc",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        register=33000,
        scale=0.01,
        rounding=2,
        allowedtypes=HYBRID,
        scan_group=SCAN_GROUP_MEDIUM,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery SOH",
        key="battery_soh",
        native_unit_of_measurement=PERCENTAGE,
        register=33001,
        scale=0.01,
        rounding=2,
        allowedtypes=HYBRID,
        icon="mdi:battery-heart",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Temperature",
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=33003,
        scale=0.1,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Firmware",
        key="battery_firmware",
        register=32003,
        # unit = REGISTER_U16,
        scale=lambda v, *a: _bytes_str(v.to_bytes(2)),
        allowedtypes=HYBRID,
        icon="mdi:information",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Hardware",
        key="battery_hardware",
        register=32004,
        # unit = REGISTER_U16,
        scale=lambda v, *a: _bytes_str(v.to_bytes(2)),
        allowedtypes=HYBRID,
        icon="mdi:information",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Rated Capacity",
        key="battery_rated_capacity",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        register=32007,  # working, from fw V27.52.3.0
        register_data_type=REGISTER_U32,
        allowedtypes=HYBRID,
        icon="mdi:battery",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Manufacturer",
        key="battery_manufacturer",
        register=32020,  # working, from fw V10.53...
        wordcount=8,
        register_data_type=REGISTER_STR,
        allowedtypes=HYBRID,
        icon="mdi:battery",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Bat. Max Cell Temperature",
        key="battery_max_cell_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        register=33009,
        scale=0.1,
        allowedtypes=HYBRID,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Bat. Max Cell Temperature ID",
        key="battery_max_cell_temperature_id",
        native_unit_of_measurement="",
        register=33008,
        allowedtypes=HYBRID,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Bat. Min Cell Voltage",
        key="battery_min_cell_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        register=33015,
        scale=0.001,
        rounding=3,
        allowedtypes=HYBRID,
        icon="mdi:battery-heart",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Bat. Min Cell Voltage ID",
        key="battery_min_cell_voltage_id",
        native_unit_of_measurement="",
        register=33014,
        allowedtypes=HYBRID,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Bat. Max Cell Voltage",
        key="battery_max_cell_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        register=33013,
        scale=0.001,
        rounding=3,
        allowedtypes=HYBRID,
        icon="mdi:battery-heart",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Bat. Max Cell Voltage ID",
        key="battery_max_cell_voltage_id",
        native_unit_of_measurement="",
        register=33012,
        allowedtypes=HYBRID,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Charge Limit",
        key="battery_charge_limit",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        scan_group=SCAN_GROUP_MEDIUM,
        register=33021,  # 32005 or *33021
        scale=0.1,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Discharge Limit",
        key="battery_discharge_limit",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        scan_group=SCAN_GROUP_MEDIUM,
        register=33023,  # 32006 or *33023
        scale=0.1,
        allowedtypes=HYBRID,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Power",
        key="battery_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=30258,
        register_data_type=REGISTER_S32,
        scan_group=SCAN_GROUP_FAST,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Charge Total",
        key="battery_charge_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31108,
        scale=0.1,
        register_data_type=REGISTER_U32,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Charge Today",
        key="battery_charge_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31003,
        scale=0.1,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Discharge Total",
        key="battery_discharge_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31110,
        scale=0.1,
        register_data_type=REGISTER_U32,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        name="Battery Discharge Today",
        key="battery_discharge_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31004,
        scale=0.1,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        name="Backup Power",
        key="backup_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=30230,
        register_data_type=REGISTER_S32,
        scan_group=SCAN_GROUP_FAST,
        allowedtypes=HYBRID | ALL_EPS_GROUP,
    ),
    SolintegModbusSensorEntityDescription(
        name="Grid Import Total",
        key="grid_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31104,  # same as 11004??
        scale=0.1,
        register_data_type=REGISTER_U32,
        icon="mdi:home-import-outline",
    ),
    SolintegModbusSensorEntityDescription(
        name="Grid Import Today",
        key="grid_import_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31001,
        scale=0.1,
        icon="mdi:home-import-outline",
    ),
    SolintegModbusSensorEntityDescription(
        name="Grid Export Total",
        key="grid_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31102,  # same as 11002??
        scale=0.1,
        register_data_type=REGISTER_U32,
        icon="mdi:home-export-outline",
    ),
    SolintegModbusSensorEntityDescription(
        name="Grid Export Today",
        key="grid_export_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31000,
        scale=0.1,
        icon="mdi:home-export-outline",
    ),
    SolintegModbusSensorEntityDescription(
        name="House Energy Total",
        key="house_energy_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31114,
        scale=0.1,
        register_data_type=REGISTER_U32,
        icon="mdi:home",
    ),
    SolintegModbusSensorEntityDescription(
        name="House Energy Today",
        key="house_energy_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=31006,
        scale=0.1,
        icon="mdi:home",
    ),
    SolintegModbusSensorEntityDescription(
        name="Meter Active Power L1",
        key="measured_power_l1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10994,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=X1 | X3,
    ),
    SolintegModbusSensorEntityDescription(
        name="Meter Active Power L2",
        key="measured_power_l2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10996,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=X3,
    ),
    SolintegModbusSensorEntityDescription(
        name="Meter Active Power L3",
        key="measured_power_l3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        scan_group=SCAN_GROUP_MEDIUM,
        register=10998,
        register_data_type=REGISTER_S32,
        entity_registry_enabled_default=False,
        allowedtypes=X3,
    ),
    SolintegModbusSensorEntityDescription(
        name="Meter Active Power",
        key="measured_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        register=11000,
        register_data_type=REGISTER_S32,
        scan_group=SCAN_GROUP_FAST,
    ),
    SolintegModbusSensorEntityDescription(
        name="Meter Grid Import Total",
        key="meter_grid_import_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=11004,  # 0?
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        icon="mdi:home-import-outline",
    ),
    SolintegModbusSensorEntityDescription(
        name="Meter Grid Export Total",
        key="meter_grid_export_total",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        register=11002,  # 0?
        register_data_type=REGISTER_U32,
        scale=0.01,
        rounding=2,
        entity_registry_enabled_default=False,
        icon="mdi:home-export-outline",
    ),
    SolintegModbusSensorEntityDescription(
        name="House Total Load",  # incl. backup
        key="house_total_load",
        value_function=value_function_house_total_load,
        depends_on=[
            "inverter_load",
            "measured_power",
        ],
        scan_group=SCAN_GROUP_FAST,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:home",
    ),
    SolintegModbusSensorEntityDescription(
        name="House Normal Load",  # w/o backup
        key="house_normal_load",
        value_function=value_function_house_normal_load,
        depends_on=[
            "inverter_load",
            "measured_power",
            "backup_power",
        ],
        scan_group=SCAN_GROUP_FAST,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        allowedtypes=HYBRID | ALL_EPS_GROUP,
        icon="mdi:home",
    ),
    # internal sensors are only used for polling values for selects, etc
    # no need for name, etc
    SolintegModbusSensorEntityDescription(
        key="battery_soc_reset",
        register=21001,
        scale=_simple_switch,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="working_mode",
        register=50000,
        scale={
            0x101: "General",
            0x102: "Economic",
            0x103: "UPS",
            0x104: "PeakShift",
            0x105: "Feed-In",
            0x200: "Off-Grid",
            0x301: "EMS ACCtrl",
            0x302: "EMS General",
            0x303: "EMS BattCtrl",
            0x304: "EMS Off-Grid",
            0x400: "ToU",
        },
        internal=True,
        # allowedtypes = HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="grid_unbalanced_output",
        register=50006,
        scale=_simple_switch,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        name="Shadow Scan",
        key="shadow_scan",
        register=25020,
        scale=_fn_mppt_mask,
        entity_registry_enabled_default=False,
        # internal = True, #leave visible for debugging
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SolintegModbusSensorEntityDescription(
        key="export_limit_switch",
        register=25100,
        scale=_simple_switch,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        key="export_limit_value",
        register=25103,
        register_data_type=REGISTER_S16,
        scale=0.1,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        key="import_limit_switch",
        register=50007,
        scale=_simple_switch,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        key="import_limit_value",
        register=50009,
        register_data_type=REGISTER_U16,
        scale=0.1,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        key="peak_shaving_max_grid_import_power",
        register=50016,
        register_data_type=REGISTER_U16,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="peak_shaving_minimum_soc",
        register=50017,
        register_data_type=REGISTER_U16,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="peak_shaving_battery_max_grid_charge",
        register=50018,
        register_data_type=REGISTER_U16,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="maximum_battery_charge_power",
        register=50020,
        register_data_type=REGISTER_U16,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="maximum_battery_discharge_power",
        register=50021,
        register_data_type=REGISTER_U16,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="peak_shaving_switch",
        register=50022,
        scale=_simple_switch,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ups_function",
        register=50001,
        scale=_simple_switch,
        allowedtypes=HYBRID,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_charge_discharge_power_target",
        register=50207,
        scale=0.01,
        register_data_type=REGISTER_S16,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_battctrl_max_ac_power_limit",
        register=50208,
        scale=0.01,
        register_data_type=REGISTER_S16,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_battctrl_min_ac_power_limit",
        register=50209,
        scale=0.01,
        register_data_type=REGISTER_S16,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_battctrl_priority_power_output",
        register=50210,
        scale={
            0: "PV",
            1: "Battery",
        },
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_acctrl_mode",
        register=50202,
        scale={
            0: "Off",
            1: "Total Power Setting",
            2: "Power Setting on each Phase",
        },
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_acctrl_total_power",
        register=50203,
        register_data_type=REGISTER_S16,
        scale=0.01,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_acctrl_phase_a_power",
        register=50204,
        register_data_type=REGISTER_S16,
        scale=0.01,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_acctrl_phase_b_power",
        register=50205,
        register_data_type=REGISTER_S16,
        scale=0.01,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="ems_acctrl_phase_c_power",
        register=50206,
        register_data_type=REGISTER_S16,
        scale=0.01,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_soc_min_ongrid",
        register=52503,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_soc_min_offgrid",
        register=52505,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_charge_current_limit",
        register=52601,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_discharge_current_limit",
        register=52603,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_soc_prot_ongrid",
        register=52502,
        scale=_simple_switch,
        internal=True,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_soc_prot_offgrid",
        register=52504,
        scale=_simple_switch,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        key="battery_soc_prot_relax",
        register=50012,
        scale=_simple_switch,
        internal=True,
        allowedtypes=HYBRID,
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Voltage L1",
        key="grid_voltage_l1",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11009,
        scale=0.1,
        allowedtypes=X3,
        icon="mdi:current-ac",
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Voltage L2",
        key="grid_voltage_l2",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11011,
        scale=0.1,
        allowedtypes=X3,
        icon="mdi:current-ac",
    ),
    SolintegModbusSensorEntityDescription(
        name="Inverter Voltage L3",
        key="grid_voltage_l3",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        scan_group=SCAN_GROUP_MEDIUM,
        register=11013,
        scale=0.1,
        allowedtypes=X3,
        icon="mdi:current-ac",
    ),
    SolintegModbusSensorEntityDescription(
        key="charge_cutoff_soc",
        register=52506,
        scale=0.1,
        internal=True,
        allowedtypes=HYBRID,
    ),
]


# ============================ plugin declaration =================================================


@dataclass(kw_only=True)
class solinteg_plugin(plugin_base):
    """
    def isAwake(self, datadict):
        return (datadict.get('run_mode', None) == 'Normal Mode')

    """

    async def async_determineInverterType(self, hub: Any, configdict: dict[str, Any]) -> int:
        _LOGGER.info("%s: trying to determine inverter type", hub.name)
        seriesnumber = await async_read_serialnr(hub)
        if not seriesnumber:
            _LOGGER.error("%s: cannot find serial number, even not for other Inverter", hub.name)

        model = await async_read_model(hub)
        if model is None or model == 0:
            _LOGGER.error("%s: could not read inverter model", hub.name)
            return 0
        else:
            self.inverter_model = _model_str(model)  # as string

        bh, bl = model // 256, model % 256
        invertertype = 0
        if bh in [30, 31, 32, 40, 41, 42, 43, 44]:
            invertertype = invertertype | HYBRID

        if bh in [30, 32, 41, 42, 43, 44]:
            invertertype = invertertype | X3
        else:
            invertertype = invertertype | X1

        if (bh == 31 and bl in [8, 9]) or (bh == 40 and bl == 0):
            mppt = 1
        elif bh == 43:
            mppt = 6
            invertertype = invertertype | MPPT6
        elif bh in [32, 41, 44]:
            mppt = 4
            invertertype = invertertype | MPPT4
        else:
            mppt = 2
            invertertype = invertertype | MPPT2

        try:
            # prepare mppt mask/dict
            _mppt_mask = 2**mppt - 1
            # copy and update
            sel_dd = _mppt_dd.copy() | {2**i: f"mppt{i + 1}" for i in range(mppt)}
            # set the options
            for i, ssel in enumerate(self.SELECT_TYPES):
                if ssel.key == "shadow_scan":
                    self.SELECT_TYPES[i] = replace(ssel, option_dict=sel_dd)  # type: ignore
                    break

            # use own mask
            for i, ssensor in enumerate(self.SENSOR_TYPES):
                if ssensor.key == "shadow_scan":
                    self.SENSOR_TYPES[i] = replace(ssensor, scale=lambda v, descr, dd: _fn_mppt_mask_ex(v, _mppt_mask))  # type: ignore
                    break
        except Exception:
            _LOGGER.error("%s: unexpected error", hub.name, exc_info=True)

        read_eps = configdict.get(CONF_READ_EPS, DEFAULT_READ_EPS)
        read_dcb = configdict.get(CONF_READ_DCB, DEFAULT_READ_DCB)
        if read_eps:
            invertertype = invertertype | EPS
        if read_dcb:
            invertertype = invertertype | DCB
        _LOGGER.info("%s: inverter type: x%x, mppt count=%s", hub.name, invertertype, mppt)

        return invertertype

    def matchInverterWithMask(self, inverterspec: int, entitymask: int, serialnumber: str = "not relevant", blacklist: Any = None) -> bool:
        # returns true if the entity needs to be created for an inverter
        genmatch = ((inverterspec & entitymask & ALL_GEN_GROUP) != 0) or (entitymask & ALL_GEN_GROUP == 0)
        xmatch = ((inverterspec & entitymask & ALL_X_GROUP) != 0) or (entitymask & ALL_X_GROUP == 0)
        hybmatch = ((inverterspec & entitymask & ALL_TYPE_GROUP) != 0) or (entitymask & ALL_TYPE_GROUP == 0)
        epsmatch = ((inverterspec & entitymask & ALL_EPS_GROUP) != 0) or (entitymask & ALL_EPS_GROUP == 0)
        dcbmatch = ((inverterspec & entitymask & ALL_DCB_GROUP) != 0) or (entitymask & ALL_DCB_GROUP == 0)
        mpptmatch = ((inverterspec & entitymask & ALL_MPPT) != 0) or (entitymask & ALL_MPPT == 0)
        if blacklist:
            for start in blacklist:
                if serialnumber.startswith(start):
                    return False
        return genmatch and xmatch and hybmatch and epsmatch and dcbmatch and mpptmatch

    def getSoftwareVersion(self, new_data: dict[str, Any]) -> str | None:
        return new_data.get("software_version", None)

    def getHardwareVersion(self, new_data: dict[str, Any]) -> str | None:
        return new_data.get("hardware_version", None)


# Energy Dashboard Virtual Device mapping
from .energy_dashboard import EnergyDashboardMapping, EnergyDashboardSensorMapping  # noqa: E402

ENERGY_DASHBOARD_MAPPING = EnergyDashboardMapping(
    plugin_name="solinteg",
    mappings=[
        # ===== SOC SENSOR =====
        # Battery SoC %
        EnergyDashboardSensorMapping(
            source_key="battery_soc",
            target_key="battery_soc",
            name="Battery SoC",
        ),
        # ===== POWER SENSORS =====
        # Grid Power
        EnergyDashboardSensorMapping(
            source_key="measured_power",
            target_key="grid_power",
            name="Grid Power",
            invert=True,
            icon="mdi:transmission-tower",
        ),
        # Solar Power
        EnergyDashboardSensorMapping(
            source_key="pv_power_total",
            target_key="solar_power",
            name="Solar Power",
        ),
        # PV Variant Power
        EnergyDashboardSensorMapping(
            source_key="pv_power_{n}",
            target_key="pv_power_{n}",
            name="PV Power {n}",
        ),
        # Battery Power
        EnergyDashboardSensorMapping(
            source_key="battery_power",
            target_key="battery_power",
            name="Battery Power",
        ),
        # Home Consumption Power
        EnergyDashboardSensorMapping(
            source_key="house_total_load",
            target_key="home_consumption_power",
            name="Home Consumption Power",
        ),
        # Grid to Battery Power (TODO)
        # EnergyDashboardSensorMapping(
        #     source_key="inverter_power",
        #     target_key="grid_to_battery_power",
        #     name="Grid to Battery Power",
        #     filter_function=lambda v: max(0 - v, 0),
        #     icon="mdi:transmission-tower-export",
        # ),
        # ===== ENERGY SENSORS =====
        # PV Variant Energy (per string).
        EnergyDashboardSensorMapping(
            source_key="pv_power_{n}",
            target_key="pv_energy_{n}",
            name="PV Energy {n}",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
        ),
        # Grid Import Energy
        EnergyDashboardSensorMapping(
            source_key="grid_import_today",
            target_key="grid_energy_import",
            name="Grid Import Energy",
        ),
        # Grid Export Energy
        EnergyDashboardSensorMapping(
            source_key="grid_export_today",
            target_key="grid_energy_export",
            name="Grid Export Energy",
        ),
        # Home Consumption Energy
        # The 'house_energy_today' sensor does not provide valid information
        # on some inverters, so use riemann sum of house load power.
        EnergyDashboardSensorMapping(
            source_key="house_load_total",
            target_key="home_consumption_energy",
            name="Home Consumption Energy",
            use_riemann_sum=True,
            filter_function=lambda v: max(0, v),
        ),
        # Battery Charge Energy
        EnergyDashboardSensorMapping(
            source_key="battery_charge_today",
            target_key="battery_energy_charge",
            name="Battery Charge Energy",
        ),
        # Battery Discharge Energy
        EnergyDashboardSensorMapping(
            source_key="battery_discharge_today",
            target_key="battery_energy_discharge",
            name="Battery Discharge Energy",
        ),
        # Grid to Battery Energy (TODO)
        # EnergyDashboardSensorMapping(
        #     source_key="e_charge_today",
        #     target_key="grid_to_battery_energy",
        #     name="Grid to Battery Energy",
        #     icon="mdi:transmission-tower-export",
        # ),
        # Solar Production Energy
        EnergyDashboardSensorMapping(
            source_key="energy_generation_today",
            target_key="solar_energy_production",
            name="Solar Production Energy",
        ),
    ],
    parallel_mode_supported=False,  # Plugin doesn't support parallel mode
)

plugin_instance = solinteg_plugin(
    ENERGY_DASHBOARD_MAPPING=ENERGY_DASHBOARD_MAPPING,
    plugin_name="solinteg",
    plugin_manufacturer="Gabriel C.",
    SENSOR_TYPES=SENSOR_TYPES,
    NUMBER_TYPES=NUMBER_TYPES,
    BUTTON_TYPES=BUTTON_TYPES,
    SELECT_TYPES=SELECT_TYPES,
    SWITCH_TYPES=[],
    TIME_TYPES=[],
    block_size=120,
    # order16=Endian.BIG,
    order32="big",
    # auto_block_ignore_readerror = True
)

# Attach Energy Dashboard mapping to plugin instance
