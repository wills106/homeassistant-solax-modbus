# Sofar Reactive Power Control

Sets a fixed reactive power on three-phase HYD hybrid inverters, using the remote power control registers 0x1105-0x1108 described in the "SOFAR Modbus User Guide" for the HYD-3PH and G3 protocol.

Set "Reactive Power: Mode" to one of the following values:

- **Disabled**: Reactive power control is switched off. The reactive power register is written as 0.
- **Enabled**: The inverter applies the reactive power setpoint.
- **Enabled + SVG**: As above, and the inverter also provides reactive power when there is no PV power (SVG, static var generator function).

Set "Reactive Power: Setpoint" to the desired reactive power in percent of the rated apparent power of the inverter (1 % of a 15 kVA inverter is 150 var). The inverter limits the reactive power it can actually deliver depending on the model.

After changing "Reactive Power: Mode" and/or "Reactive Power: Setpoint" press "Reactive Power: Update" to commit the values to the inverter.

## Things to know

- The registers are volatile. They are kept in RAM, not in EEPROM, so frequent updates do not wear the inverter memory. After a restart of the inverter the mode is off and the setpoint is 0 until "Reactive Power: Update" is pressed again. An automation can compare the "Power Control" and "Reactive Power Setting" sensors with the desired values and press the button when they differ.
- "Reactive Power: Mode" and "Reactive Power: Setpoint" hold the values that will be written. The diagnostic sensors "Power Control", "Active Power Export Limit", "Active Power Import Limit" and "Reactive Power Setting" show what the inverter reports for registers 0x1105-0x1108.
- The four registers are written as one block. The active power limits and the active power enable bit are written back as last read, so an active power limit set by other means is kept. Nothing is written until these registers have been read at least once.
- There is one setpoint for the whole inverter. It cannot be set per phase.
- The sign of the setpoint is not described in the Sofar guide. On a HYD 15KTL-3PH a positive setpoint moved the grid connection towards inductive (reactive power import) and the "Reactive Power Output Total" sensor of the inverter went negative. Check the direction on your own meter before leaving a setpoint active.
- The inverter only provides reactive power while it is connected to the grid. In the waiting state there is no compensation.
- Only the fixed reactive power mode is supported here. The power factor mode (register 0x1109) is not exposed.
