#!/usr/bin/env python3
"""
Dayette Heater Precision Thermostat Daemon
Emulates a tight 1°F thermostat:
1. Listens for the user selecting Eco mode and setting a target temperature.
2. Waits for the target temperature to remain stable for settle_time_sec (default 20s).
3. Takes over control:
   - When ambient < target, commands heat mode ('low' or 'high').
   - When ambient >= target, commands 'fan' to let the ceramic element rest.
   - When ambient <= target - drop_delta, commands heat mode again.
   - Enforces a minimum cycle dwell time (min_cycle_sec) to prevent relay short-cycling.
4. If the user turns the heater off or manually switches to any other mode, the daemon
   cleanly disengages without fighting manual controls.
5. Exports live status to /run/user/<uid>/heater/ (ambient, target, state, power, mode,
   status.json) atomically only on actual state changes for inotify consumers and Conky.
6. Uses non-persistent sockets with socketRetryLimit=1, adaptive polling, exponential
   backoff, and optional Philips Hue smart plug watchdog power-cycling to protect the
   embedded Tuya BK7231N lwIP network stack.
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


def load_config(path: Path = CONFIG_PATH):
    with open(path, "r") as f:
        return json.load(f)


def create_device(dev_id, ip, local_key, version=3.4, persistent_socket=False, socket_timeout=3):
    """Create a configured tinytuya.Device with single-shot retries to protect BK7231N lwIP."""
    d = tinytuya.Device(dev_id, ip, local_key, version=version)
    d.set_socketPersistent(persistent_socket)
    d.set_socketNODELAY(True)
    d.set_socketTimeout(socket_timeout)
    d.set_socketRetryLimit(1)
    return d


def send_mode(device, mode: str, pre_delay: float = 0.5, sleep_fn=time.sleep) -> bool:
    """
    Send mode change (DPS '4') with a brief pre-delay so the BK7231N finishes closing
    the previous status TCP PCB, and verify the response for errors.
    """
    if pre_delay > 0:
        sleep_fn(pre_delay)
    try:
        res = device.set_value("4", mode)
        if isinstance(res, dict) and "Error" in res:
            logger.warning(f"Failed to set mode '{mode}': {res}")
            return False
        return True
    except Exception as e:
        logger.warning(f"Exception while setting mode '{mode}': {e}")
        return False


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


def export_state_file(filename: str, content: str, cache: dict, runtime_dir: Path = RUNTIME_DIR, force: bool = False):
    """Atomically write file only if content has changed, preserving inotify events."""
    if not force and cache.get(filename) == content:
        return
    cache[filename] = content
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        target_path = runtime_dir / filename
        tmp_path = runtime_dir / f".{filename}.tmp"
        with open(tmp_path, "w") as f:
            f.write(content.strip() + "\n")
        tmp_path.replace(target_path)
    except Exception as e:
        logger.debug(f"Failed to write runtime state file {filename}: {e}")


def export_all_state(
    power,
    current_mode,
    target,
    ambient,
    thermostat_active,
    thermostat_state,
    locked_target,
    cache,
    runtime_dir: Path = RUNTIME_DIR,
    now_fn=time.time,
):
    effective_target = locked_target if thermostat_active and locked_target is not None else target
    export_state_file("ambient", str(ambient) if ambient is not None else "", cache, runtime_dir)
    export_state_file("target", str(effective_target) if effective_target is not None else "", cache, runtime_dir)
    export_state_file("power", "ON" if power else "OFF", cache, runtime_dir)
    export_state_file("mode", str(current_mode), cache, runtime_dir)
    export_state_file("state", str(thermostat_state), cache, runtime_dir)

    status_payload = {
        "ambient": ambient,
        "target": effective_target,
        "power": power,
        "mode": current_mode,
        "thermostat_active": thermostat_active,
        "thermostat_state": thermostat_state,
        "locked_target": locked_target,
    }
    payload_key = json.dumps(status_payload, sort_keys=True)
    if cache.get("status.json_key") != payload_key:
        cache["status.json_key"] = payload_key
        full_payload = dict(status_payload, updated_at=int(now_fn()))
        export_state_file("status.json", json.dumps(full_payload, indent=2), cache, runtime_dir, force=True)


def export_offline_state(cache: dict, runtime_dir: Path = RUNTIME_DIR, now_fn=time.time):
    """Mark runtime state as OFFLINE when consecutive communication failures occur."""
    export_state_file("state", "OFFLINE", cache, runtime_dir)
    payload_key = json.dumps({"thermostat_state": "OFFLINE"}, sort_keys=True)
    if cache.get("status.json_key") != payload_key:
        cache["status.json_key"] = payload_key
        offline_payload = {
            "ambient": cache.get("ambient", ""),
            "target": cache.get("target", ""),
            "power": cache.get("power") == "ON",
            "mode": cache.get("mode", "unknown"),
            "thermostat_active": False,
            "thermostat_state": "OFFLINE",
            "locked_target": None,
            "updated_at": int(now_fn()),
        }
        export_state_file("status.json", json.dumps(offline_payload, indent=2), cache, runtime_dir, force=True)


def trigger_hue_watchdog(
    config,
    last_reboot_time: float,
    last_missing_check_time: float = 0.0,
    now_fn=time.time,
    sleep_fn=time.sleep,
    urlopen_fn=urllib.request.urlopen,
):
    """
    Attempts to power-cycle the heater via a Philips Hue Smart Plug.
    Returns (rebooted: bool, last_reboot_time: float, last_missing_check_time: float).
    """
    watchdog_cfg = config.get("hue_watchdog", {})
    if not watchdog_cfg.get("enabled", False):
        return False, last_reboot_time, last_missing_check_time

    cooldown = watchdog_cfg.get("cooldown_seconds", 600)
    missing_cooldown = watchdog_cfg.get("missing_plug_cooldown_seconds", 300)
    now = now_fn()

    if now - last_reboot_time < cooldown:
        logger.debug("[HUE WATCHDOG] In reboot cooldown period, skipping power-cycle attempt.")
        return False, last_reboot_time, last_missing_check_time

    if last_missing_check_time > 0 and (now - last_missing_check_time < missing_cooldown):
        logger.debug("[HUE WATCHDOG] In missing-plug check cooldown, skipping Hue bridge query.")
        return False, last_reboot_time, last_missing_check_time

    user_id = watchdog_cfg.get("user_id") or os.environ.get("HUE_USER_ID")
    if not user_id:
        logger.warning("[HUE WATCHDOG] Enabled but no user_id found in config or HUE_USER_ID environment.")
        return False, last_reboot_time, now

    bridge_host = watchdog_cfg.get("bridge_host", "hue")
    plug_name = watchdog_cfg.get("plug_name", "Heater")
    off_seconds = watchdog_cfg.get("off_seconds", 5)

    try:
        url = f"http://{bridge_host}/api/{user_id}/lights"
        req = urllib.request.Request(url)
        with urlopen_fn(req, timeout=5) as r:
            lights = json.loads(r.read())

        plug_id = None
        for lid, info in lights.items():
            if info.get("name", "").strip().lower() == plug_name.strip().lower():
                plug_id = lid
                break

        if not plug_id:
            logger.info(
                f"[HUE WATCHDOG] Plug '{plug_name}' not found on Hue bridge ({bridge_host}). "
                f"Waiting for plug to be installed and paired (next check in {missing_cooldown}s)."
            )
            return False, last_reboot_time, now

        logger.warning(
            f"[HUE WATCHDOG] Communication failure threshold reached. "
            f"Power-cycling Hue plug '{plug_name}' (ID {plug_id}) for {off_seconds}s..."
        )
        state_url = f"http://{bridge_host}/api/{user_id}/lights/{plug_id}/state"

        # Turn OFF
        req_off = urllib.request.Request(state_url, data=b'{"on": false}', method="PUT")
        with urlopen_fn(req_off, timeout=5):
            pass

        sleep_fn(off_seconds)

        # Turn ON
        req_on = urllib.request.Request(state_url, data=b'{"on": true}', method="PUT")
        with urlopen_fn(req_on, timeout=5):
            pass

        logger.info(f"[HUE WATCHDOG] Power-cycle complete for '{plug_name}'.")
        return True, now, 0.0

    except Exception as e:
        logger.warning(f"[HUE WATCHDOG] Failed to cycle Hue plug '{plug_name}': {e}")
        return False, last_reboot_time, now


class ThermostatController:
    """State machine for 1°F precision thermostat with short-cycling protection and clean manual override."""

    def __init__(
        self,
        heat_mode: str = "low",
        drop_delta: int = 1,
        settle_time: int = 20,
        min_cycle_sec: int = 90,
        poll_interval: int = 15,
        poll_interval_resting: int = 25,
        poll_interval_idle: int = 45,
    ):
        self.heat_mode = heat_mode
        self.drop_delta = drop_delta
        self.settle_time = settle_time
        self.min_cycle_sec = min_cycle_sec
        self.poll_interval = poll_interval
        self.poll_interval_resting = poll_interval_resting
        self.poll_interval_idle = poll_interval_idle

        self.active = False
        self.user_target = None
        self.last_seen_target = None
        self.target_settle_start = None
        self.last_commanded_mode = None
        self.state = "IDLE"  # IDLE, SETTLING, HEATING, RESTING
        self.last_cycle_change_time = None

    def reset(self):
        self.active = False
        self.user_target = None
        self.last_seen_target = None
        self.target_settle_start = None
        self.last_commanded_mode = None
        self.state = "IDLE"
        self.last_cycle_change_time = None

    def next_poll_interval(self, power: bool) -> int:
        if not power or self.state == "IDLE":
            return self.poll_interval_idle
        if self.state == "RESTING":
            return self.poll_interval_resting
        return self.poll_interval

    def step(self, power: bool, current_mode: str, raw_target, ambient_temp, now: float, send_mode_fn) -> str:
        """
        Advance the state machine by one poll.
        Returns the effective current_mode (updated immediately if a mode command succeeded).
        """
        # If unit is turned off, reset state machine
        if not power:
            if self.active:
                logger.info("Heater powered off. Disengaging custom thermostat.")
            self.reset()
            return current_mode

        # 1. Detect User Selecting Eco Mode & Setting Target
        if current_mode == "eco":
            if (
                raw_target != self.last_seen_target
                or (self.active and self.last_commanded_mode is not None)
                or (not self.active and self.target_settle_start is None)
            ):
                self.last_seen_target = raw_target
                self.target_settle_start = now
                self.active = False
                self.user_target = None
                self.last_commanded_mode = None
                self.last_cycle_change_time = None
                self.state = "SETTLING"
                logger.info(
                    f"Eco mode detected with Target={raw_target}°F. "
                    f"Waiting {self.settle_time}s for target to stabilize..."
                )
            elif not self.active and self.target_settle_start is not None:
                elapsed = now - self.target_settle_start
                if elapsed >= self.settle_time:
                    self.user_target = raw_target
                    self.active = True
                    self.target_settle_start = None
                    logger.info(
                        f"[TAKEOVER] Target stabilized at {self.user_target}°F for {self.settle_time}s. "
                        f"Custom 1°F thermostat taking over!"
                    )

        # 2. Check for Manual Override across all modes (low, high, fan) while active
        if self.active and self.last_commanded_mode is not None and current_mode != "eco":
            if current_mode != self.last_commanded_mode:
                logger.info(
                    f"User manually switched mode to '{current_mode}' "
                    f"(expected '{self.last_commanded_mode}'). Disengaging custom thermostat."
                )
                self.reset()
                return current_mode

        # 3. Active Thermostat State Machine
        if self.active and self.user_target is not None and ambient_temp is not None:
            if self.state in ("SETTLING", "IDLE"):
                if ambient_temp < self.user_target:
                    logger.info(
                        f"[HEAT ON] Ambient ({ambient_temp}°F) < Target ({self.user_target}°F). "
                        f"Switching to '{self.heat_mode}'."
                    )
                    if send_mode_fn(self.heat_mode):
                        self.last_commanded_mode = self.heat_mode
                        self.state = "HEATING"
                        self.last_cycle_change_time = now
                        current_mode = self.heat_mode
                else:
                    logger.info(
                        f"[REST] Ambient ({ambient_temp}°F) >= Target ({self.user_target}°F). "
                        f"Switching to 'fan' to rest."
                    )
                    if send_mode_fn("fan"):
                        self.last_commanded_mode = "fan"
                        self.state = "RESTING"
                        self.last_cycle_change_time = now
                        current_mode = "fan"

            elif self.state == "HEATING":
                if ambient_temp >= self.user_target:
                    elapsed_cycle = (
                        (now - self.last_cycle_change_time)
                        if self.last_cycle_change_time is not None
                        else self.min_cycle_sec
                    )
                    if elapsed_cycle < self.min_cycle_sec:
                        remaining = int(self.min_cycle_sec - elapsed_cycle)
                        logger.debug(
                            f"[DWELL] Target reached ({ambient_temp}°F >= {self.user_target}°F), "
                            f"holding '{self.heat_mode}' for {remaining}s to prevent short-cycling."
                        )
                    else:
                        logger.info(
                            f"[TARGET REACHED] Ambient ({ambient_temp}°F) >= Target ({self.user_target}°F). "
                            f"Switching to 'fan' to let heating element rest."
                        )
                        if send_mode_fn("fan"):
                            self.last_commanded_mode = "fan"
                            self.state = "RESTING"
                            self.last_cycle_change_time = now
                            current_mode = "fan"

            elif self.state == "RESTING":
                threshold = self.user_target - self.drop_delta
                if ambient_temp <= threshold:
                    elapsed_cycle = (
                        (now - self.last_cycle_change_time)
                        if self.last_cycle_change_time is not None
                        else self.min_cycle_sec
                    )
                    if elapsed_cycle < self.min_cycle_sec:
                        remaining = int(self.min_cycle_sec - elapsed_cycle)
                        logger.debug(
                            f"[DWELL] Temp dropped ({ambient_temp}°F <= {threshold}°F), "
                            f"holding 'fan' for {remaining}s to prevent short-cycling."
                        )
                    else:
                        logger.info(
                            f"[TEMP DROPPED] Ambient ({ambient_temp}°F) <= Threshold ({threshold}°F). "
                            f"Switching to '{self.heat_mode}' to re-engage heating element."
                        )
                        if send_mode_fn(self.heat_mode):
                            self.last_commanded_mode = self.heat_mode
                            self.state = "HEATING"
                            self.last_cycle_change_time = now
                            current_mode = self.heat_mode

        return current_mode


def sleep_interruptible(seconds: int):
    for _ in range(int(seconds)):
        if not running:
            break
        time.sleep(1)


def main():
    config = load_config()
    dev_id = config["device_id"]
    ip = config["ip"]
    local_key = config["local_key"]
    version = config.get("version", 3.4)
    poll_interval = config.get("poll_interval_sec", 15)
    poll_interval_resting = config.get("poll_interval_resting_sec", 25)
    poll_interval_idle = config.get("poll_interval_idle_sec", 45)
    drop_delta = config.get("drop_delta_f", 1)
    heat_mode = config.get("heat_mode", "low")
    settle_time = config.get("settle_time_sec", 20)
    min_cycle_sec = config.get("min_cycle_sec", 90)
    verbose = config.get("verbose_logging", False)
    persistent_socket = config.get("persistent_socket", False)
    socket_timeout = config.get("socket_timeout_sec", 3)
    max_backoff = config.get("max_backoff_sec", 45)

    logger.info(f"Starting Dayette Precision Thermostat Daemon for {dev_id} at {ip}")
    logger.info(
        f"Config: heat_mode={heat_mode}, drop_delta={drop_delta}°F, settle_time={settle_time}s, "
        f"min_cycle={min_cycle_sec}s, poll={poll_interval}/{poll_interval_resting}/{poll_interval_idle}s, "
        f"persistent_socket={persistent_socket}, socket_timeout={socket_timeout}s, max_backoff={max_backoff}s"
    )
    logger.info(f"Exposing runtime resources at {RUNTIME_DIR}")

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    d = create_device(dev_id, ip, local_key, version, persistent_socket, socket_timeout)

    consecutive_failures = 0
    last_logged_summary = None
    state_file_cache = {}
    cached_dps = {}

    watchdog_cfg = config.get("hue_watchdog", {})
    watchdog_enabled = watchdog_cfg.get("enabled", False)
    max_failures_reboot = watchdog_cfg.get("max_failures_before_reboot", 5)
    post_reboot_wait = watchdog_cfg.get("post_reboot_wait_seconds", 20)
    last_reboot_time = 0.0
    last_missing_check_time = 0.0

    controller = ThermostatController(
        heat_mode=heat_mode,
        drop_delta=drop_delta,
        settle_time=settle_time,
        min_cycle_sec=min_cycle_sec,
        poll_interval=poll_interval,
        poll_interval_resting=poll_interval_resting,
        poll_interval_idle=poll_interval_idle,
    )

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
                    f"Failed to read status (attempt {consecutive_failures}): {status}, "
                    f"backing off {backoff_time}s to allow socket recovery..."
                )

                if consecutive_failures >= 3:
                    export_offline_state(state_file_cache)
                    if consecutive_failures % 3 == 0:
                        cached_dps.clear()
                        d = create_device(dev_id, ip, local_key, version, persistent_socket, socket_timeout)

                if watchdog_enabled and consecutive_failures >= max_failures_reboot:
                    rebooted, last_reboot_time, last_missing_check_time = trigger_hue_watchdog(
                        config, last_reboot_time, last_missing_check_time
                    )
                    if rebooted:
                        consecutive_failures = 0
                        cached_dps.clear()
                        d = create_device(dev_id, ip, local_key, version, persistent_socket, socket_timeout)
                        logger.info(f"[HUE WATCHDOG] Waiting {post_reboot_wait}s for heater Wi-Fi rejoin...")
                        sleep_interruptible(post_reboot_wait)
                        continue

                if consecutive_failures % 10 == 3:
                    new_ip = find_device_ip(dev_id)
                    if new_ip and new_ip != ip:
                        ip = new_ip
                        cached_dps.clear()
                        d = create_device(dev_id, ip, local_key, version, persistent_socket, socket_timeout)
                        consecutive_failures = 0

                sleep_interruptible(backoff_time)
                continue

            consecutive_failures = 0
            cached_dps.update(status["dps"])

            power = cached_dps.get("1", False)
            current_mode = cached_dps.get("4", "unknown")
            raw_target = cached_dps.get("14")
            ambient_temp = cached_dps.get("15")

            state_info = (
                f"Power={power}, Mode={current_mode}, Target={raw_target}°F, Ambient={ambient_temp}°F "
                f"[Thermostat: active={controller.active}, state={controller.state}, locked_target={controller.user_target}]"
            )
            if verbose or state_info != last_logged_summary:
                logger.info(f"Poll: {state_info}")
                last_logged_summary = state_info

            effective_mode = controller.step(
                power=power,
                current_mode=current_mode,
                raw_target=raw_target,
                ambient_temp=ambient_temp,
                now=time.time(),
                send_mode_fn=lambda m: send_mode(d, m),
            )
            if effective_mode != current_mode:
                cached_dps["4"] = effective_mode

            export_all_state(
                power,
                effective_mode,
                raw_target,
                ambient_temp,
                controller.active,
                controller.state,
                controller.user_target,
                state_file_cache,
            )

            next_wait = controller.next_poll_interval(power)

        except Exception as e:
            logger.error(f"Error during poll loop: {e}", exc_info=False)
            consecutive_failures += 1
            try:
                d.close()
            except Exception:
                pass
            if consecutive_failures >= 3:
                export_offline_state(state_file_cache)
                if consecutive_failures % 3 == 0:
                    cached_dps.clear()
                    d = create_device(dev_id, ip, local_key, version, persistent_socket, socket_timeout)
            backoff_time = min(poll_interval * (2 ** max(0, consecutive_failures - 1)), max_backoff)
            sleep_interruptible(backoff_time)
            continue

        sleep_interruptible(next_wait)

    logger.info("Dayette Precision Thermostat Daemon stopped.")


if __name__ == "__main__":
    main()
