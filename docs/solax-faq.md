# SolaX FAQ

## How to find firmware version?

SolaX products (TODO - find out which, maybe only gen4?) provide a "firmware version", however it's stuck at the initial release version number. You need to get internal code. 

* SolaX Gen3 Hybrid - "Firmware Version DSP" & "Firmware Version ARM" (Disabled by default)
* SolaX X3 Hybrid G4 - `27 07 26` means firmware versions DSP V1.27 and ARM V1.26
* SolaX Pocket WiFi 3.0 - internal code `10.16` means firmware version V3.010.16

## Unable to change values (read only)

If you can read values, but unable to adjust select / number you need to change the select "Lock State" from "Locked" to "Unlocked". Might need performing again following a full Power Cycle.

X3-MIC Gen1 does not expose a readable lock-state register. Use the "Unlock Advanced Settings" button before changing settings. This writes the required advanced unlock value (`6868`) without attempting to read back a lock state. Use "Lock Settings" to lock the settings again.

![Image of SolaX Lock State](images/solax-lock-state.png)

## How to connect PocketWiFi 3.0 to my Wi-Fi network?

You can use the SolaX cloud app or do it manually:

- Connect to the hotspot your dongle transmits TODO example.
- Navigate to <http://5.8.8.8/> or <http://192.168.10.10/> (test both, depends on firmware of the dongle, may change after an update). Username is `admin` and default password your dongle SN (it's in the SSID and printed on the label)
- You can use static IP or DHCP, static IP is recommended, as the IP won't change after your router reboot. Common mistake is that static IP is set in DHCP address range, don't do that! Refer to your router which IPs you can use. Fill in the details and submit.
![SolaX PocketWiFi network settings](images/solax-pocketwifi-network-settings.png)
- Your device will connect to your Wi-Fi network, the device will remain reachable over its Wi-Fi hotspot and you can also connect by the IP you have set in your network.

## I have lost my entities on restart / update using PocketWiFi 3.0

Pocket WiFi 3.0 with Firmware V3.004.03 and above is only officially supported.
- **Ensure Firmware is up-to-date (Contact SolaX)**
- Restart your rooter and then reload the integration in Home Assistant.
- If that doesn't work you can unplug PocketWifi 3.0 for 30 seconds and plug it in again, then reload the integration.

## I have multiple inverters in parallel mode (master-slave) and need help with configuration

**Good news:** The integration now has full support for parallel mode systems with active testing and validation!

For comprehensive guidance on parallel mode setup, configuration, and troubleshooting, see: **[SolaX Parallel Mode Documentation](solax-parallel-mode.md)**

Quick tips:
- You can connect to individual inverters if they have separate LAN/WAN interfaces
- PM (Parallel Mode) sensors appear when connecting to the master inverter
- Remote control **only works through the master inverter**
- Master automatically aggregates data from all inverters in parallel mode

For detailed setup instructions, sensor descriptions, and troubleshooting, refer to the parallel mode documentation above.

## The maximum export limit is too low

For systems with a parallel mode setup, the default export limit can be too low.
To adapt this, there is a disabled entity called `config_max_export`. If you enable that entity, you can configure your own export limit (may require a restart).

## The export_control_user limit is wrong by a factor 10

Some inverters behave differently compared to the other inverters of same model. To correct this, we have created a normally disabled control entity namded `config_export_control_limit_readscale`. Enablethis entity (please wait 30 seconds to let it appear) and set it to either 0.1, 1.0 or 10.0. The scaling should now be fine with one of these 3 scaling factors.

## After remote control, inverter oscillates between import and export with SoC >= 98%

When finishing remote control (setting mode to Disabled) when the battery SoC is around 98% or higher, some inverters will oscillate between import and export, and keep doing so until the SoC drops to 97% or a large (>>1kW) load is applied. The cause of this behaviour is currently unknown. Refer to [issue #1658](https://github.com/wills106/homeassistant-solax-modbus/issues/1658).

As a workaround, the "Battery Charge Upper SOC" entity (`number.solax_battery_charge_upper_soc`) can be used to limit the SoC of the battery. Setting this to 97% prevents the undesirable behaviour at the expense of stopping the battery reaching full charge outside the remote control session.

## I have a hardware power meter measuring the house_load. Can it replace the built-in house load measurement?

If the external house_load power meter has a sensor entity in HA, you can select it as the source for this integration's house_load and house_load_alt entities.
House load is used in the VPP autorepeat loops to adapt the required power in the submodes.
To activate your external sensor, use the `External House Load Source` entity (a dropdown menu) and select the appropriate power meter entity (typically W, or kW).
From now on, house_load and house_load_alt will show the power value measured by this external device.
The VPP autorepeat loop has a configurable smoothing filter to avoid oscillations when load or PV changes. This smoothing filter by default delays changes gradually over 5 polling intervals.
If the external house_load sensor is active, oscillations are much less likely, so the `Filter Smoothing Factor (Mode 8)` entity on the Remote Control Auto device can be set to 1 instead of the default 5. This will make the system respond faster.
This has been tested with a low-cost Shelly 3EM-63 (W or T) device. This device has the advantage that it does not take any space on the DIN distribution rail. It simply sits under/above a circuit breaker.

## Auto-repeat remote control loops don't start when triggered

Thypically this is caused by a missing sensor dependency. In such a case you will see a warning in the logs to indicate which entity is missing.

```
   stopping powercontrolmode8_trigger because a required control input is invalid: ['house_load_alt']
```

To resolve this, check whether the listed control entities are potentially disabled and if so enable them. It is also possible a register read failed leaving them with an invalid value.

The most common cause of this is `house_load_alt`. This was previously disabled by default, however is now required. It is not possible for the plugin to automatically re-enable a sensor so this will have to be done manually. The sensor is located in the "Remote Control Auto" child device called "House Load and Loss".


