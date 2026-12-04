# Dayette Heater Service Audit (`heater_daemon.py`)

Reviewed files:
- `/home/mainmeister/wiki/projects/dayette-heater/heater_daemon.py`
- `/home/mainmeister/wiki/projects/dayette-heater/config.json`
- `/home/mainmeister/.config/systemd/user/dayette-heater.service`

---

## 1. High-Impact Dependability Fixes (Bugs & lwIP Stress)

### 1.1 `tinytuya` Default `socketRetryLimit = 5` Hammers the BK7231N
- **What's happening:** `heater_daemon.py` never calls `d.set_socketRetryLimit(1)`. Verified in the project venv: `tinytuya.Device` defaults to `socketRetryLimit=5` and `connection_timeout=5`.
- **Impact:** Every single failed `d.status()` silently hammers the heater's 256 KB RAM `lwIP` stack with **5 back-to-back TCP connect + v3.4 crypto handshakes** (~25–30s of continuous retries) before returning one error to the daemon. This actively worsens socket lockups and explains the ~45s gaps between `attempt 1` and `attempt 2` in the journal.
- **Fix:** Set `d.set_socketRetryLimit(1)` (and `d.set_socketTimeout(3)`), letting our own backoff loop handle retries cleanly.

### 1.2 `d.set_value()` Return Value Is Ignored & Fires Immediately After `status()`
- **What's happening:** Lines 316, 321, 331, 339, 349, 357 call `d.set_value("4", ...)` without checking the result, and immediately transition `thermostat_state` and `daemon_last_commanded_mode`.
- **Impact:**
  1. With `persistent_socket=false`, `set_value()` opens a second TCP + v3.4 session-key handshake milliseconds after `status()` closed the first, risking a PCB collision on the BK7231N.
  2. If `set_value()` fails (`Err 914`/timeout), the daemon's internal state diverges from the hardware, and Conky displays contradictory `mode` vs `state` until the next poll.
- **Fix:** Wrap commands in a helper `send_mode(d, mode)` that sleeps `0.5s` after `status()` (so the MCU finishes closing its TCP PCB), checks `res` for `"Error"` / missing `"dps"`, updates `current_mode` on success, and only commits the state transition if the command actually succeeded.

### 1.3 Manual Override Logic Is Partially Broken Across the 4 Modes (`low`, `high`, `eco`, `fan`)
- **What's happening:** Line 304 checks:
  ```python
  if current_mode not in (daemon_last_commanded_mode, "fan", "eco", heat_mode):
  ```
  Because `heat_mode == "low"`, that tuple covers 3 of the 4 modes (`low`, `fan`, `eco`).
- **Impact:**
  - While `RESTING` (daemon commanded `fan`), if you manually switch the heater to `low`, line 304 does **not** disengage; instead line 352 (`[ENFORCE REST]`) fights you and forces it back to `fan`.
  - While `HEATING` (daemon commanded `low`), if you manually switch to `fan`, line 304 does **not** disengage; instead line 334 (`[ENFORCE HEAT]`) forces it back to `low`.
  - Only `high` actually disengages the thermostat.
- **Fix:** Once `send_mode()` verifies commands succeeded, any poll where `current_mode != daemon_last_commanded_mode` (except `eco`, which re-enters `SETTLING` to pick up a new target) is a genuine manual override by the user and should cleanly disengage the thermostat instead of fighting it.

### 1.4 Relay Short-Cycling Protection (Sensor Jitter at 1°F Boundary)
- **What's happening:** The NTC temperature sensor reports integer °F values and bounces `±1°F` near boundaries (observed in journal: `73°F -> 74°F -> 73°F` within 45s).
- **Impact:** With `drop_delta_f = 1` and `poll_interval_sec = 15`, boundary jitter can toggle the mechanical heater relay `low -> fan -> low` every 15–30 seconds, causing relay contact wear, PTC thermal cycling, and repeated beeps.
- **Fix:** Add a minimum dwell timer (e.g. `min_cycle_sec: 90` or `120`) before switching between `HEATING` and `RESTING` (still allowing immediate manual off/override).

### 1.5 Hue Watchdog Edge Cases
- **No cooldown when plug is missing:** Lines 135–140 return `last_reboot_time` (`0`) when the plug isn't found, so attempts 5, 6, 7... hit the Hue Bridge HTTP API on every single failure. Add a separate check cooldown (e.g. log/query once every 5–10 minutes while waiting for pairing).
- **Post-reboot recovery:** After a real power cycle, the daemon currently sleeps the full 120s backoff without resetting `consecutive_failures` or recreating the `tinytuya.Device` object. Resetting `consecutive_failures = 0`, recreating `d`, and waiting ~20s for Wi-Fi rejoin gives much faster recovery.
- **Power-loss behavior note:** Dayette SH002 boots in `Power=False` (standby) after an AC power cycle, which resets `thermostat_active = False`. Worth deciding whether you want the daemon to stay safely OFF after a watchdog reboot (safest default) or optionally re-enable heating if it was actively heating before the freeze.

### 1.6 Stale State Visibility & `tinytuya.Device` Hygiene
- **Offline indicator for Conky:** During an outage (`consecutive_failures >= 3`), `/run/user/1000/heater/state` still shows stale `HEATING`/`IDLE` from before the dropout. Exporting `OFFLINE` makes dropouts immediately visible on your desktop.
- **Recreate `Device` on repeated failures:** Recreating `tinytuya.Device(...)` after 3+ consecutive failures clears any stale internal `seqno` or session state inside `tinytuya`, and clearing `cached_dps` prevents stale values from mixing with partial delta payloads.

---

## 2. Efficiency Improvements

### 2.1 Adaptive Polling Interval (Cut BK7231N Churn by 50–75%)
- **What's happening:** The daemon polls every 15s 24/7 — **5,760 full TCP + AES-ECB handshakes per day**, even when the heater is turned OFF for 20 hours straight.
- **Fix:** Use adaptive polling:
  - `HEATING` / `SETTLING`: `15s` (tight temperature control)
  - `RESTING`: `20–30s`
  - `IDLE` / `Power=False`: `45–60s`
  This dramatically reduces lwIP PCB churn on the microcontroller without sacrificing thermostat precision.

### 2.2 Stop Rewriting `status.json` Every Poll
- **What's happening:** Line 95 puts `"updated_at": int(time.time())` inside `status.json` before checking the deduplication cache. Because the timestamp changes every second, `status.json` is rewritten and atomically renamed on every poll, breaking `inotify` deduplication.
- **Fix:** Only rewrite `status.json` when one of the actual state fields changes (comparing the payload without `updated_at`, then stamping `updated_at` when writing).

### 2.3 Responsiveness & Defaults Cleanup
- **Lower `settle_time_sec`** from `60` to `15–20`s and `max_backoff_sec` from `120` to `45`s so manual `eco` adjustments take over quickly and transient glitches recover faster.
- **Fix code default mismatch:** Line 178 defaults `persistent_socket` to `True` (and docstring line 14 still says "Uses persistent sockets") even though `config.json` sets it to `false`.
- **Systemd unit (`dayette-heater.service`):** Add `Environment=PYTHONUNBUFFERED=1` and `TimeoutStopSec=10s` for clean, immediate journal flushing and shutdowns.
