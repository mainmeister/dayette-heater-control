# Dayette Heater Precision Thermostat Daemon

A lightweight Python daemon for local LAN control of the **DAYETTE PTC Ceramic Space Heater (Model SH002)** using Tuya Local protocol. It replaces the heater's flawed factory thermostat with a precise, software-driven 1°F hysteresis state machine.

---

## The Problem

The Dayette SH002 space heater features a built-in "ECO" thermostat mode, but its factory firmware implements a hardcoded **4°F (2°C) deadband**:

1. You set the desired temperature (e.g. 78°F).
2. The heater runs until the internal sensor reaches 78°F, cuts power to the PTC heating element, and runs the fan for 30 seconds to cool down.
3. **The bug/flaw:** The factory firmware will **not** re-engage the heating element until the ambient temperature drops a full **4°F** below the setpoint (down to 74°F).
4. If you try to reselect Eco mode while the temperature is only 1–2 degrees below your target, the heater's firmware treats it as still inside the shutoff deadband, rejects the command after ~5 seconds, and drops back into Fan mode.

In practice, a room has to become uncomfortably cold before the heater wakes back up, making Eco mode nearly unusable.

---

## The Solution

This daemon runs locally on your home network (e.g. on a Linux server, Raspberry Pi, or local PC) and communicates directly with the heater over Wi-Fi via `tinytuya`. It operates completely locally with **zero cloud dependencies** during operation.

### How It Works

1. **Natural Interaction:** You turn on the heater and set your desired temperature in Eco mode using either the physical buttons on the heater or the OEM mobile app ("Smart Home Life" by SHLSW).
2. **Settling Window:** The daemon detects Eco mode and waits `settle_time_sec` (default 20 seconds) from your last adjustment to let your target setpoint stabilize.
3. **State Machine Takeover:**
   - **Heating:** If `ambient < target`, the daemon engages heat mode (`low` 750W or `high` 1500W).
   - **Resting:** When `ambient >= target`, the daemon switches the unit to `fan`, allowing the ceramic PTC heating element to rest.
   - **Precision Re-trigger:** Once the room drops **1°F** below your target (`ambient <= target - 1°F`), the daemon commands the heating element back on.
   - **Short-Cycling Protection:** Enforces a minimum dwell timer (`min_cycle_sec`, default 90 seconds) between heating and resting transitions so ±1°F sensor jitter does not chatter the mechanical relay.
4. **Clean Manual Override:** Turning the heater off or manually switching to any other mode (`high`, `low`, or `fan` different from what the daemon commanded) automatically disengages the custom thermostat and returns the daemon to idle without fighting your controls.

### Key Architectural Features

- **BK7231N lwIP Protection:** Uses non-persistent sockets with `socketRetryLimit=1`, verified mode commands with a brief PCB-close pause, and automatic `Device` recreation after repeated failures to prevent lwIP socket exhaustion.
- **Adaptive Polling:** Polls every 15s during `HEATING`/`SETTLING`, 25s during `RESTING`, and 45s when `IDLE` or powered off, cutting microcontroller TCP/crypto churn by 50–75%.
- **Dynamic DHCP Discovery:** If your router reassigns the heater's local IP address, the daemon detects connection loss and broadcasts a local UDP scan to find the device's new IP automatically.
- **Zero Command Spam:** Commands are issued strictly on verified state transitions (heat ↔ rest). Periodic polls are 100% read-only queries, eliminating redundant Wi-Fi traffic and beeps.
- **Runtime IPC & Desktop Integration:** Atomically publishes live state to `/run/user/<uid>/heater/` (RAM-disk `tmpfs`) strictly on actual state changes (including `status.json` deduplication and `OFFLINE` status during outages), enabling efficient `inotify` consumers and Conky widgets.

---

## Shared Runtime Endpoints (`/run/user/<uid>/heater/`)

The daemon continuously exposes live metrics in the user runtime directory (`tmpfs` in RAM):

| File | Example Value | Description |
| :--- | :--- | :--- |
| `ambient` | `77` | Current room temperature (°F) |
| `target` | `78` | Active target temperature (°F) |
| `state` | `HEATING` / `RESTING` / `IDLE` / `SETTLING` / `OFFLINE` | Current state machine phase |
| `power` | `ON` / `OFF` | Device power state |
| `mode` | `low` / `high` / `fan` / `eco` | Active hardware mode |
| `status.json` | `{"ambient": 77, ...}` | Full JSON snapshot with epoch timestamp |

Files are written atomically and only touched when the value actually changes, enabling efficient `inotify` event-driven subscriptions without polling.

---

## Hardware Data Points (DPS)

The Dayette SH002 exposes the following Tuya data points (v3.4 protocol):

| DPS | Function | Type | Values |
| :--- | :--- | :--- | :--- |
| **1** | Power | Boolean | `true` (On) / `false` (Standby) |
| **4** | Mode | String | `'low'` (750W), `'high'` (1500W), `'eco'`, `'fan'` |
| **7** | Oscillation | Boolean | `true` / `false` |
| **8** | Child Lock | Boolean | `true` / `false` |
| **14** | Target Temp | Integer | 41°F - 95°F (5°C - 35°C) |
| **15** | Ambient Temp | Integer | Current temperature measured by internal probe |
| **19** | Countdown Timer | String | `'cancel'`, etc. |
| **21** | Timer Remaining | Integer | Remaining minutes |
| **102** | Display / Screen | Boolean | `true` (LED on) / `false` (LED off) |
| **103** | Auto-Off Limit | Integer | Default 1440 min (24 hours) |

---

## Hardware Architecture & Internal Chipset

For technical readers and reverse engineers, the Dayette SH002 internal architecture is built on the standard Tuya appliance reference design:

### 1. Main SoC & Wireless Controller
* **Module:** Tuya **CBU** or **CB3S** Wi-Fi & BLE module (MAC vendor prefix `38:a5:c9` - Tuya Smart Inc.).
* **Chipset:** **Beken BK7231N** (32-bit RISC MCU @ 120 MHz, 2MB Flash, 256KB RAM).
* **Protocol:** Tuya LAN Protocol v3.4 over local TCP port 6668.
* **Firmware Note:** Because the module uses the BK7231N chipset, it is technically compatible with [OpenBeken](https://github.com/openshwprojects/OpenBK7231T_App) open-source firmware. However, this local daemon achieves full cloud-free LAN control without needing to disassemble the glued housing or solder to UART pads.

### 2. User Interface & Display Board (Top Panel)
* **Display Driver:** **Titan Micro TM1650** (or AIP1650) I2C LED driver IC. Multiplexes the 2-digit 7-segment temperature display and auxiliary status LEDs (Power, Mode, Oscillation, Child Lock).
* **Capacitive Touch Controller:** **TC309** (or Tontek TTP229 / Holtek BS814A) capacitive touch IC communicating via I2C to detect button presses under the top panel.
* **Buzzer:** Piezoelectric buzzer driven by an S8050 NPN transistor for keypress confirmation.

### 3. Power Supply & Logic Rails
* **AC-DC Primary Stage:** Offline converter (e.g. Viper12A, LNK304, or HLK-20M12) converting 120V AC down to an intermediate **12V DC** rail for relay coils and the fan blower.
* **DC-DC Step-Down:** Synchronous buck converter (e.g. Fitipower FR9885) or linear LDO stepping 12V down to **3.3V DC** for the BK7231N SoC, capacitive touch IC, and display driver.

### 4. Power Switching & Heating Elements
* **Relay Driver:** **ULN2001D** or **ULN2003A** Darlington transistor array with built-in inductive kickback suppression diodes.
* **Relays:** Dual 12VDC power relays (10A/16A rating, Songle/HF32FA series):
  * **Relay 1:** Low heat primary PTC ceramic element (750W).
  * **Relay 2:** High heat secondary PTC ceramic element (750W, totaling 1500W).
* **Motors:** Shaded-pole AC motor for cross-flow blower fan, plus a 4W synchronous motor driving the 90° mechanical oscillation gearbox.

### 5. Sensors & Safety Interlocks
* **Ambient Temperature Probe:** **NTC 3950 thermistor** (10kΩ/100kΩ) mounted near the rear air intake grill and connected to the SoC's internal ADC.
* **Tip-Over Protection:** Mechanical ball-tilt switch that trips if the unit tilts past ~30°.
* **Overheat Cutoffs:** Auto-resetting bimetal thermal switch (65°C–75°C) and a non-resettable thermal fuse (115°C–121°C) in series with the AC line.

---

## Extracting the Device Credentials (`local_key`)

To communicate with the heater locally, you need its **Device ID** and 16-character **Local Key**.

Because the OEM app (**Smart Home Life** by SHLSW, package `znkit.miffy.saas.siwei`) is a white-label Tuya app, standard Tuya Developer Portal linking QR codes may fail. However, the local key can easily be extracted directly from Android logcat:

1. Enable **Developer Options** and **USB Debugging** on your Android phone.
2. Connect your phone to your computer via USB.
3. Open the "Smart Home Life" app and view your heater's screen.
4. Run:
   ```bash
   adb logcat -d | grep -i "localkey"
   ```
   You will find a line containing:
   ```text
   localkey: xxxxxxxxxxxxxxxx, devId: eb8944219995b262cd69wy
   ```
5. Save this 16-character key and device ID for `config.json`.

---

## Installation & Setup

### 1. Prerequisites
- Python 3.10+
- `tinytuya`

Clone the repository and set up a virtual environment:

```bash
git clone https://github.com/mainmeister/dayette-heater-control.git
cd dayette-heater-control

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configuration
Copy the example configuration:

```bash
cp config.example.json config.json
```

Edit `config.json` with your device details:

```json
{
  "device_id": "eb8944219995b262cd69wy",
  "ip": "192.168.1.100",
  "local_key": "YOUR_16_CHAR_KEY",
  "version": 3.4,
  "poll_interval_sec": 15,
  "poll_interval_resting_sec": 25,
  "poll_interval_idle_sec": 45,
  "drop_delta_f": 1,
  "heat_mode": "low",
  "settle_time_sec": 20,
  "min_cycle_sec": 90,
  "verbose_logging": false,
  "persistent_socket": false,
  "socket_timeout_sec": 3,
  "max_backoff_sec": 45,
  "hue_watchdog": {
    "enabled": true,
    "bridge_host": "hue",
    "user_id": "YOUR_HUE_USER_ID",
    "plug_name": "Heater",
    "max_failures_before_reboot": 5,
    "off_seconds": 5,
    "post_reboot_wait_seconds": 20,
    "cooldown_seconds": 600,
    "missing_plug_cooldown_seconds": 300
  }
}
```

- `poll_interval_sec` / `poll_interval_resting_sec` / `poll_interval_idle_sec`: Adaptive polling intervals for `HEATING`/`SETTLING` (`15s`), `RESTING` (`25s`), and `IDLE`/standby (`45s`).
- `drop_delta_f`: Degrees Fahrenheit below setpoint that triggers heating (default: `1`).
- `heat_mode`: Heat level to use when thermostat fires: `"low"` (750W, quiet) or `"high"` (1500W, fast).
- `settle_time_sec`: Time in seconds to wait for temperature adjustment to stabilize before taking over (default: `20`).
- `min_cycle_sec`: Minimum dwell time in seconds between `HEATING` and `RESTING` transitions to prevent relay short-cycling from sensor jitter (default: `90`).
- `verbose_logging`: `true` logs every heartbeat; `false` logs only state transitions.
- `persistent_socket`: `false` opens a clean connection per poll; prevents internal socket buffer desynchronization.
- `socket_timeout_sec`: Per-query socket timeout in seconds with `socketRetryLimit=1` (default: `3`).
- `max_backoff_sec`: Maximum seconds to wait during exponential backoff when a connection drop occurs (default: `45`).
- `hue_watchdog`: Optional hardware power-cycle watchdog via a Philips Hue Smart Plug:
  - `enabled`: Automatically power-cycles the smart plug when connection failures exceed the threshold.
  - `plug_name`: Name of the Hue plug in the Philips Hue app (e.g. `"Heater"`).
  - `max_failures_before_reboot`: Number of consecutive communication failures before power-cycling (default: `5`).
  - `off_seconds`: Duration to keep the outlet turned off (default: `5`).
  - `post_reboot_wait_seconds`: Seconds to wait for the heater to boot and rejoin Wi-Fi after a power cycle (default: `20`).
  - `cooldown_seconds`: Minimum time between automatic reboot attempts (default: `600`).
  - `missing_plug_cooldown_seconds`: Cooldown between Hue Bridge queries while waiting for the plug to be paired (default: `300`).

### 3. Running Tests

```bash
.venv/bin/python3 -m unittest test_heater_daemon.py -v
```

### 4. Running as a Systemd Service

To run automatically in the background on Linux:

1. Copy the service unit file to your user systemd directory:
   ```bash
   mkdir -p ~/.config/systemd/user
   cp dayette-heater.service ~/.config/systemd/user/
   ```

2. Adjust the paths in `~/.config/systemd/user/dayette-heater.service` if your repository is in a different location.

3. Enable and start the service:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable dayette-heater.service
   systemctl --user start dayette-heater.service
   ```

4. Follow live logs:
   ```bash
   journalctl --user -u dayette-heater.service -f
   ```

### 5. Desktop UI & Conky Widget

As soon as the service starts, it creates `/run/user/<uid>/heater/` in RAM and populates the runtime files on the very first status poll.

A ready-to-run Conky desktop widget configuration is included (`heater.conkyrc`). It renders a sleek, semi-transparent status box with a large ambient temperature display:

```bash
conky -c heater.conkyrc &
```

You can also read or monitor the files directly from any shell script or desktop panel plugin:

```bash
# Instant read in any script:
echo "Room temp: $(cat /run/user/1000/heater/ambient)°F"

# Event-driven wait using inotify (fires only when temperature changes):
inotifywait -q -e close_write /run/user/1000/heater/ambient
```

---

## License

MIT License. See [LICENSE](LICENSE) for details.
