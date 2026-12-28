# Astro A30 Battery Tray

A lightweight Windows system tray utility for monitoring the Logitech ASTRO A30 wireless headset over its USB LIGHTSPEED receiver.

The application listens for unsolicited HID battery reports from the receiver, displays the battery percentage in the system tray, and provides charging alerts, runtime estimates, and battery history. No Logitech software or Bluetooth connection is required.

## Features

- Battery percentage in 1% increments.
- Color-coded tray icon: blue for normal use, green when charging, and red at 20% or below.
- Low battery (20%) and critical battery (10%) notifications.
- Configurable charge target alerts at 80%, 85%, or 90%.
- Optional full-charge notification.
- Estimated remaining battery life and charging time.
- Runtime trend based on collected discharge measurements.
- Seven-day battery history chart.
- Automatic reconnection and locally saved settings.
- Optional debug logging with automatic size-based log rotation.
- Passive HID monitoring — no commands are sent to the headset or receiver.

## Supported devices

| Device | Vendor ID | Product ID |
| --- | --- | --- |
| ASTRO A30 PlayStation/PC USB-A LIGHTSPEED receiver | `0x9886` | `0x0050` |

The script is intended for Windows 10/11. Other A30 receiver variants have not been verified and may require changes to the USB product ID or report parsing.

## Installation

1. Install [Python 3](https://www.python.org/downloads/windows/) for Windows.
2. Download or clone this repository and extract it to a permanent folder.
3. Open PowerShell or Command Prompt in that folder and install the dependencies:

   ```powershell
   py -3 -m pip install --upgrade hidapi Pillow pystray winotify
   ```

   If the Python launcher (`py`) is unavailable, use `python` instead. Install `hidapi`, not the unrelated package named `hid`.

4. Connect your ASTRO A30 LIGHTSPEED receiver and turn on the headset.
5. Start the utility:

   ```powershell
   py -3 astro_a30_battery_tray.pyw
   ```

   Once the dependencies are installed, you can also double-click the `.pyw` file to launch it without a console, provided Windows associates that file type with Python.

## Usage

Hover over the tray icon to see the last reported battery percentage, charging status, and estimated runtime or charging time. Right-click the icon for additional options:

| Option | Description |
| --- | --- |
| Battery History (7 days) | Open a chart of recent battery readings. |
| Full Charge Alert | Enable or disable the full-charge notification. |
| Show Runtime Trend | Show the learned runtime and comparison with the best recorded estimate. |
| Debug Log | Toggle routine diagnostic logging on or off (enabled by default). Warnings and errors are still logged. |
| Charge Target Alert | Select Off, 80%, 85%, or 90%. |
| Open Health Log Folder | Open the folder containing the application's local data. |
| Quit | Close the utility. |

If the icon is not visible, check the hidden icons area of the Windows taskbar.

## Run automatically at Windows startup

Use the current user's Startup folder to launch the utility every time you sign in to Windows.

1. Ensure the script is in a permanent location, for example:

   ```text
   C:\Tools\AstroA30\astro_a30_battery_tray.pyw
   ```

2. Find the path to the windowless Python interpreter by running:

   ```powershell
   py -3 -c "import os, sys; print(os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'))"
   ```

3. Press **Win + R**, enter `shell:startup`, and press **Enter**.
4. Right-click inside the Startup folder and select **New > Shortcut**.
5. Enter the full path to `pythonw.exe`, followed by the full path to the script. For example:

   ```text
   "C:\Users\YourName\AppData\Local\Programs\Python\Python312\pythonw.exe" "C:\Tools\AstroA30\astro_a30_battery_tray.pyw"
   ```

   Replace both paths with your actual locations.

6. Name the shortcut **Astro A30 Battery Tray** and click **Finish**.
7. Double-click the shortcut to test it.

The use of `pythonw.exe` prevents a console window from appearing. The script also prevents multiple instances from running simultaneously.

To disable automatic startup, remove the shortcut from the Startup folder. If upgrading to new version restarting script is required.

## How it works

The A30's LIGHTSPEED receiver sends unsolicited battery reports over a vendor-specific HID interface:

- Usage Page: `0xFF03`
- Usage: `0x0001`
- Report ID: `0xF2`

The script reads these reports through HIDAPI and extracts the battery percentage and charging state. Report offsets below are zero-based and include the report ID:

| Byte | Meaning |
| --- | --- |
| 18 | Battery percentage (1% increments). |
| 19 | Battery percentage rounded down to the nearest 10%. |
| 20 | Charge status (`0x02` charging, `0x00` not charging). |

### Known limitations

- Active battery polling is not available on the tested LIGHTSPEED receiver. This application relies on unsolicited reports, not Bluetooth polling.
- A first battery reading may take some time to arrive. Plugging in or unplugging the headset's charging cable may trigger a report.
- During normal use, reports have been observed roughly every 26–31 minutes per 1% discharge. Charging reports arrive more frequently. The displayed value is the last reported reading, not a continuously refreshed measurement.
- The tray icon may retain the last known percentage when the headset is disconnected. Check the tooltip for connection status.
- Runtime, charging time, and full-charge notifications are estimates or heuristics, not direct measurements of battery capacity. The charging model was derived from a limited set of observed reports.
- The runtime trend needs sufficient discharge samples to establish a baseline. It is not a direct battery health measurement.

## Local data

By default, files are stored in:

```text
%USERPROFILE%\.astro_a30\
```

| File | Contents |
| --- | --- |
| `state.json` | Last battery reading, settings, and learned runtime data. |
| `debug.log` | HID reports and state changes when debug logging is enabled, plus warnings and errors. |
| `debug.log.1`–`debug.log.5` | Retained debug log archives, newest to oldest. |
| `battery_health.csv` | Recorded charging and discharging sessions. |
| `history.csv` | Timestamped battery history. |
| `history.png` | Generated seven-day history chart. |

The data stays on your PC.

### Debug logging and rotation

Debug logging is enabled by default and can be switched on or off from the tray menu. Your preference is saved between restarts. Disabling routine debug logging does not affect battery monitoring, alerts, runtime learning, or CSV history. Warnings and errors continue to be recorded for troubleshooting.

The debug log rotates automatically at approximately 1 MiB. Up to five numbered, uncompressed archives are retained; the oldest is removed when a new archive is created. Under normal operation, the active log and archives use about 6 MiB in total. When rebuilding missing battery history, the utility also reads the retained archives in chronological order.

These settings can be changed near the beginning of the script:

```python
LOG_DIR = None                # Default: local app data folder
LOG_MAX_BYTES = 1 * 1024 * 1024  # 1 MiB per log file
LOG_BACKUP_COUNT = 5            # Number of retained archives
```

## Troubleshooting

- **No icon:** Check the hidden tray icons. Run the script from a terminal using `py -3 astro_a30_battery_tray.pyw` to see startup errors.
- **Missing Python modules:** Re-run the dependency installation command using the same Python interpreter used to launch the script.
- **Waiting for packet:** Check that the LIGHTSPEED receiver is connected and the headset is powered on. Try connecting or disconnecting the charging cable and wait for a battery report.
- **Unsupported receiver:** Verify the VID/PID in Windows Device Manager.
- **Incorrect or missing notifications:** Check Windows notification settings and Focus Assist / Do Not Disturb.
- **Other issues:** Check `debug.log` and its numbered archives in the local data folder (or the configured `LOG_DIR`). Enable Debug Log in the tray menu before reproducing an issue if you need HID captures.

## Contributing

Bug reports, HID packet captures, support for other receiver variants, and improvements are welcome.

When reporting a device or protocol issue, please include the headset and receiver model, USB VID/PID, Windows version, relevant HID reports from the debug log, and the expected versus observed battery level. Review logs for any information you do not wish to share before uploading them.

## Disclaimer

This is an unofficial, independently developed utility. It is not affiliated with Logitech or ASTRO Gaming. Use it at your own discretion.
