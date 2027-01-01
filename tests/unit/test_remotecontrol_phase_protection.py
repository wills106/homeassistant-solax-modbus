"""Mode 1 phase envelope protection when a phase is already at or above the breaker limit."""

from typing import Any

from custom_components.solax_modbus.const import BUTTONREPEAT_LOOP
from custom_components.solax_modbus.plugin_solax import autorepeat_function_remotecontrol_recompute


def _overloaded_phase_data() -> dict[str, Any]:
    # measured_power is negative for import: L2 imports ~8 kW at 230 V (~35 A) while the breaker limit is 32 A (0.95 x 32 = 30.4 A)
    return {
        "remotecontrol_power_control": "Enabled Power Control",
        "remotecontrol_set_type": "Set",
        "remotecontrol_active_power": 3000,
        "remotecontrol_duration": 20,
        "remotecontrol_import_limit": 20000,
        "export_control_user_limit": 20000,
        "measured_power": -9000,
        "battery_capacity": 50,
        "pv_power_total": 0,
        "inverter_power": 0,
        "battery_power_charge": 0,
        "house_load": 9000,
        "measured_power_l1": -500,
        "measured_power_l2": -8000,
        "measured_power_l3": -500,
        "grid_voltage_l1": 230,
        "grid_voltage_l2": 230,
        "grid_voltage_l3": 230,
        "main_breaker_current_limit": 32,
    }


def test_phase_above_limit_does_not_raise() -> None:
    result = autorepeat_function_remotecontrol_recompute(BUTTONREPEAT_LOOP, None, _overloaded_phase_data())
    assert isinstance(result, dict)
    assert "data" in result
