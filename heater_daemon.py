#!/usr/bin/env python3
"""
Dayette Heater Precision Thermostat Daemon
Emulates a tight 1°F thermostat:
1. Listens for the user selecting Eco mode and setting a target temperature.
2. Waits for the target temperature to remain stable for 60 seconds (user finished adjusting).
3. Takes over control:
   - When ambient < target, commands heat mode ('low' or 'high').
   - When ambient >= target, commands 'fan' to let the ceramic element rest.
   - When ambient <= target - drop_delta, commands heat mode again.
4. If the user turns the heater off or manually overrides mode, the daemon disengages.
5. Exports live status to /run/user/<uid>/heater/ (ambient, target, state, power, mode, status.json)
   atomically on every status change for inotify consumers, Conky, and desktop widgets.
6. Uses persistent sockets and exponential backoff to protect the embedded Tuya lwIP network stack.
"""

import json
import logging
import os
import signal
import sys
import time
import urllib.request
from pathlib import Path
import tinytuya

CONFIG_PATH = Path(__file__).parent / "config.json"
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "heater"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout
)
logger = logging.getLogger("heater_daemon")

running = True

def handle_signal(sig, frame):
    global running
    logger.info(f"Received signal {sig}, stopping daemon gracefully...")
    running = False

signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)

def load_config():
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)

def find_device_ip(dev_id):
    logger.info(f"Scanning local LAN for device {dev_id}...")
    try:
        devices = tinytuya.deviceScan(False, 5)
        for ip, dev in devices.items():
            if dev.get("id") == dev_id or dev.get("gwId") == dev_id:
                logger.info(f"Discovered device {dev_id} at IP {ip}")
                return ip
    except Exception as e:
        logger.warning(f"Scan failed: {e}")
    return None

def export_state_file(filename: str, content: str, cache: dict):
    """Atomically write file only if content has changed, preserving inotify events."""
    if cache.get(filename) == content:
        return
    cache[filename] = content
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        target_path = RUNTIME_DIR / filename
        tmp_path = RUNTIME_DIR / f".{filename}.tmp"
        with open(tmp_path, "w") as f:
            f.write(content.strip() + "\n")
        tmp_path.replace(target_path)
    except Exception as e:
        logger.debug(f"Failed to write runtime state file {filename}: {e}")

def export_all_state(power, current_mode, target, ambient, thermostat_active, thermostat_state, locked_target, cache):
    effective_target = locked_target if thermostat_active and locked_target is not None else target
    export_state_file("ambient", str(ambient) if ambient is not None else "", cache)
    export_state_file("target", str(effective_target) if effective_target is not None else "", cache)
    export_state_file("power", "ON" if power else "OFF", cache)
    export_state_file("mode", str(current_mode), cache)
    export_state_file("state", str(thermostat_state), cache)

    json_data = json.dumps({
        "ambient": ambient,
        "target": effective_target,
        "power": power,
        "mode": current_mode,
        "thermostat_active": thermostat_active,
        "thermostat_state": thermostat_state,
        "locked_target": locked_target,
        "updated_at": int(time.time())
    }, indent=2)
    export_state_file("status.json", json_data, cache)

def trigger_hue_watchdog(config, last_reboot_time):
    """
    Attempts to power-cycle the heater via a Philips Hue Smart Plug.
    Returns the timestamp of the reboot if executed, or last_reboot_time if skipped/failed.
    """
    watchdog_cfg = config.get("hue_watchdog", {})
    if not watchdog_cfg.get("enabled", False):
        return last_reboot_time

    cooldown = watchdog_cfg.get("cooldown_seconds", 600)
    now = time.time()
    if now - last_reboot_time < cooldown:
        logger.debug("[HUE WATCHDOG] In cooldown period, skipping power-cycle attempt.")
        return last_reboot_time

    user_id = watchdog_cfg.get("user_id") or os.environ.get("HUE_USER_ID")
    if not user_id:
        logger.warning("[HUE WATCHDOG] Enabled but no user_id found in config or HUE_USER_ID environment.")
        return last_reboot_time

    bridge_host = watchdog_cfg.get("bridge_host", "hue")
    plug_name = watchdog_cfg.get("plug_name", "Heater")
    off_seconds = watchdog_cfg.get("off_seconds", 5)

    try:
        url = f"http://{bridge_host}/api/{user_id}/lights"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=5) as r:
            lights = json.loads(r.read())

        plug_id = None
        for lid, info in lights.items():
            if info.get("name", "").strip().lower() == plug_name.strip().lower():
                plug_id = lid
                break

        if not plug_id:
            logger.info(
                f"[HUE WATCHDOG] Plug '{plug_name}' not found on Hue bridge ({bridge_host}). "
                f"Waiting for plug to be installed and paired."
            )
            return last_reboot_time

        logger.warning(
            f"[HUE WATCHDOG] Communication failure threshold reached. "
            f"Power-cycling Hue plug '{plug_name}' (ID {plug_id}) for {off_seconds}s..."
        )
        state_url = f"http://{bridge_host}/api/{user_id}/lights/{plug_id}/state"

        # Turn OFF
        req_off = urllib.request.Request(state_url, data=b'{"on": false}', method="PUT")
        with urllib.request.urlopen(req_off, timeout=5) as r:
            pass

        time.sleep(off_seconds)

        # Turn ON
        req_on = urllib.request.Request(state_url, data=b'{"on": true}', method="PUT")
        with urllib.request.urlopen(req_on, timeout=5) as r:
            pass

        logger.info(f"[HUE WATCHDOG] Power-cycle complete for '{plug_name}'.")
        return now

    except Exception as e:
        logger.warning(f"[HUE WATCHDOG] Failed to cycle Hue plug '{plug_name}': {e}")
        return last_reboot_time

def main():
    config = load_config()
    dev_id = config["device_id"]
    ip = config["ip"]
    local_key = config["local_key"]
    version = config.get("version", 3.4)
    poll_interval = config.get("poll_interval_sec", 15)
    drop_delta = config.get("drop_delta_f", 1)
    heat_mode = config.get("heat_mode", "low")
    settle_time = config.get("settle_time_sec", 60)
    verbose = config.get("verbose_logging", True)
    persistent_socket = config.get("persistent_socket", True)
    max_backoff = config.get("max_backoff_sec", 120)

    logger.info(f"Starting Dayette Precision Thermostat Daemon for {dev_id} at {ip}")
    logger.info(
        f"Config: heat_mode={heat_mode}, drop_delta={drop_delta}°F, settle_time={settle_time}s, "
        f"poll={poll_interval}s, persistent_socket={persistent_socket}, max_backoff={max_backoff}s"
    )
    logger.info(f"Exposing runtime resources at {RUNTIME_DIR}")

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    d = tinytuya.Device(dev_id, ip, local_key, version=version)
    d.set_socketPersistent(persistent_socket)
    d.set_socketNODELAY(True)
    d.set_socketTimeout(5)

    consecutive_failures = 0
    last_logged_summary = None
    state_file_cache = {}
    cached_dps = {}

    watchdog_cfg = config.get("hue_watchdog", {})
    watchdog_enabled = watchdog_cfg.get("enabled", False)
    max_failures_reboot = watchdog_cfg.get("max_failures_before_reboot", 5)
    last_reboot_time = 0

    # Thermostat state machine
    thermostat_active = False
    user_target = None
    last_seen_target = None
    target_settle_start = None
    daemon_last_commanded_mode = None
    thermostat_state = "IDLE"  # IDLE, SETTLING, HEATING, RESTING

    while running:
        try:
            status = d.status()
            if not status or "dps" not in status:
                consecutive_failures += 1
                try:
                    d.close()
                except Exception:
                    pass

                backoff_time = min(poll_interval * (2 ** (consecutive_failures - 1)), max_backoff)
                logger.warning(
                    f"Failed to read status (attempt {consecutive_failures}), "
                    f"backing off {backoff_time}s to allow socket recovery..."
                )

                if watchdog_enabled and consecutive_failures >= max_failures_reboot:
                    last_reboot_time = trigger_hue_watchdog(config, last_reboot_time)

                if consecutive_failures % 10 == 3:
                    new_ip = find_device_ip(dev_id)
                    if new_ip and new_ip != ip:
                        ip = new_ip
                        d.address = ip
                        consecutive_failures = 0

                for _ in range(backoff_time):
                    if not running:
                        break
                    time.sleep(1)
                continue

            consecutive_failures = 0
            cached_dps.update(status["dps"])

            power = cached_dps.get("1", False)
            current_mode = cached_dps.get("4", "unknown")
            raw_target = cached_dps.get("14")
            ambient_temp = cached_dps.get("15")

            state_info = (
                f"Power={power}, Mode={current_mode}, Target={raw_target}°F, Ambient={ambient_temp}°F "
                f"[Thermostat: active={thermostat_active}, state={thermostat_state}, locked_target={user_target}]"
            )
            if verbose or state_info != last_logged_summary:
                logger.info(f"Poll: {state_info}")
                last_logged_summary = state_info

            # If unit is turned off, reset state machine
            if not power:
                if thermostat_active:
                    logger.info("Heater powered off. Disengaging custom thermostat.")
                thermostat_active = False
                user_target = None
                last_seen_target = None
                target_settle_start = None
                thermostat_state = "IDLE"
                daemon_last_commanded_mode = None
                export_all_state(power, current_mode, raw_target, ambient_temp, thermostat_active, thermostat_state, user_target, state_file_cache)
                for _ in range(poll_interval):
                    if not running:
                        break
                    time.sleep(1)
                continue

            # 1. Detect User Selecting Eco Mode & Setting Target
            if current_mode == "eco":
                if raw_target != last_seen_target or thermostat_active:
                    last_seen_target = raw_target
                    target_settle_start = time.time()
                    thermostat_active = False
                    thermostat_state = "SETTLING"
                    logger.info(f"Eco mode detected with Target={raw_target}°F. Waiting {settle_time}s for target to stabilize...")
                elif target_settle_start is None and not thermostat_active:
                    last_seen_target = raw_target
                    target_settle_start = time.time()
                    thermostat_state = "SETTLING"
                    logger.info(f"Eco mode detected with Target={raw_target}°F. Waiting {settle_time}s for target to stabilize...")
                elif target_settle_start is not None and not thermostat_active:
                    elapsed = time.time() - target_settle_start
                    if elapsed >= settle_time:
                        user_target = raw_target
                        thermostat_active = True
                        target_settle_start = None
                        logger.info(
                            f"[TAKEOVER] Target stabilized at {user_target}°F for {settle_time}s. "
                            f"Custom 1°F thermostat taking over!"
                        )

            # 2. Check for Manual Intervention while active
            if thermostat_active and daemon_last_commanded_mode:
                if current_mode not in (daemon_last_commanded_mode, "fan", "eco", heat_mode):
                    logger.info(f"User manually switched mode to '{current_mode}'. Disengaging custom thermostat.")
                    thermostat_active = False
                    user_target = None
                    thermostat_state = "IDLE"
                    daemon_last_commanded_mode = None

            # 3. Active Thermostat State Machine
            if thermostat_active and user_target is not None and ambient_temp is not None:
                if thermostat_state in ("SETTLING", "IDLE"):
                    if ambient_temp < user_target:
                        logger.info(f"[HEAT ON] Ambient ({ambient_temp}°F) < Target ({user_target}°F). Switching to '{heat_mode}'.")
                        d.set_value("4", heat_mode)
                        daemon_last_commanded_mode = heat_mode
                        thermostat_state = "HEATING"
                    else:
                        logger.info(f"[REST] Ambient ({ambient_temp}°F) >= Target ({user_target}°F). Switching to 'fan' to rest.")
                        d.set_value("4", "fan")
                        daemon_last_commanded_mode = "fan"
                        thermostat_state = "RESTING"

                elif thermostat_state == "HEATING":
                    if ambient_temp >= user_target:
                        logger.info(
                            f"[TARGET REACHED] Ambient ({ambient_temp}°F) >= Target ({user_target}°F). "
                            f"Switching to 'fan' to let heating element rest."
                        )
                        d.set_value("4", "fan")
                        daemon_last_commanded_mode = "fan"
                        thermostat_state = "RESTING"
                    elif current_mode != heat_mode:
                        logger.info(
                            f"[ENFORCE HEAT] State is HEATING but device mode is '{current_mode}'. "
                            f"Re-commanding '{heat_mode}'."
                        )
                        d.set_value("4", heat_mode)
                        daemon_last_commanded_mode = heat_mode

                elif thermostat_state == "RESTING":
                    threshold = user_target - drop_delta
                    if ambient_temp <= threshold:
                        logger.info(
                            f"[TEMP DROPPED] Ambient ({ambient_temp}°F) <= Threshold ({threshold}°F). "
                            f"Switching to '{heat_mode}' to re-engage heating element."
                        )
                        d.set_value("4", heat_mode)
                        daemon_last_commanded_mode = heat_mode
                        thermostat_state = "HEATING"
                    elif current_mode not in ("fan", "eco"):
                        logger.info(
                            f"[ENFORCE REST] State is RESTING but device mode is '{current_mode}'. "
                            f"Re-commanding 'fan'."
                        )
                        d.set_value("4", "fan")
                        daemon_last_commanded_mode = "fan"

            # Export updated state files on every poll / state change
            export_all_state(power, current_mode, raw_target, ambient_temp, thermostat_active, thermostat_state, user_target, state_file_cache)

        except Exception as e:
            logger.error(f"Error during poll loop: {e}", exc_info=False)
            consecutive_failures += 1
            try:
                d.close()
            except Exception:
                pass
            backoff_time = min(poll_interval * (2 ** max(0, consecutive_failures - 1)), max_backoff)
            for _ in range(backoff_time):
                if not running:
                    break
                time.sleep(1)
            continue

        for _ in range(poll_interval):
            if not running:
                break
            time.sleep(1)

    logger.info("Dayette Precision Thermostat Daemon stopped.")

if __name__ == "__main__":
    main()
