#!/usr/bin/env python3
"""Unit tests for Dayette Heater Precision Thermostat Daemon."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import heater_daemon as hd


class FakeHTTPResponse:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestDeviceAndSendMode(unittest.TestCase):
    def test_create_device_sets_single_retry_and_timeout(self):
        d = hd.create_device("dev1", "192.168.1.50", "0123456789abcdef", version=3.4, persistent_socket=False, socket_timeout=3)
        self.assertEqual(d.socketRetryLimit, 1)
        self.assertEqual(d.connection_timeout, 3)
        self.assertFalse(d.socketPersistent)

    def test_send_mode_success_on_dps_dict_and_none(self):
        slept = []
        dev = MagicMock()
        dev.set_value.return_value = {"dps": {"4": "low"}}
        self.assertTrue(hd.send_mode(dev, "low", pre_delay=0.5, sleep_fn=slept.append))
        self.assertEqual(slept, [0.5])

        dev.set_value.return_value = None  # Tuya v3.4 empty ACK
        self.assertTrue(hd.send_mode(dev, "fan", pre_delay=0.0))

    def test_send_mode_failure_on_error_dict_or_exception(self):
        dev = MagicMock()
        dev.set_value.return_value = {"Error": "Check device key or version", "Err": "914", "Payload": None}
        self.assertFalse(hd.send_mode(dev, "low", pre_delay=0.0))

        dev.set_value.side_effect = OSError("Connection reset by peer")
        self.assertFalse(hd.send_mode(dev, "low", pre_delay=0.0))


class TestThermostatController(unittest.TestCase):
    def _make_ctrl(self, **kwargs):
        defaults = dict(
            heat_mode="low",
            drop_delta=1,
            settle_time=20,
            min_cycle_sec=90,
            poll_interval=15,
            poll_interval_resting=25,
            poll_interval_idle=45,
        )
        defaults.update(kwargs)
        return hd.ThermostatController(**defaults)

    def test_eco_settle_takeover_and_heating(self):
        ctrl = self._make_ctrl()
        commands = []
        send_ok = lambda m: (commands.append(m) or True)

        # Detect eco mode at t=100
        mode = ctrl.step(True, "eco", 78, 75, 100.0, send_ok)
        self.assertEqual(ctrl.state, "SETTLING")
        self.assertFalse(ctrl.active)
        self.assertEqual(mode, "eco")
        self.assertEqual(commands, [])

        # Still settling at t=115
        ctrl.step(True, "eco", 78, 75, 115.0, send_ok)
        self.assertEqual(ctrl.state, "SETTLING")
        self.assertFalse(ctrl.active)

        # Target stabilized at t=120 -> takeover & switch to low
        mode = ctrl.step(True, "eco", 78, 75, 120.0, send_ok)
        self.assertTrue(ctrl.active)
        self.assertEqual(ctrl.state, "HEATING")
        self.assertEqual(ctrl.user_target, 78)
        self.assertEqual(mode, "low")
        self.assertEqual(commands, ["low"])

    def test_failed_command_does_not_corrupt_state(self):
        ctrl = self._make_ctrl()
        ctrl.step(True, "eco", 78, 75, 100.0, lambda m: True)

        # Takeover at t=120, but send_mode fails
        mode = ctrl.step(True, "eco", 78, 75, 120.0, lambda m: False)
        self.assertTrue(ctrl.active)
        self.assertEqual(ctrl.state, "SETTLING")  # Did not falsely enter HEATING
        self.assertIsNone(ctrl.last_commanded_mode)
        self.assertEqual(mode, "eco")

        # Next poll succeeds -> immediately retries and cleanly enters HEATING without another settle wait
        mode = ctrl.step(True, "eco", 78, 75, 135.0, lambda m: True)
        self.assertEqual(ctrl.state, "HEATING")
        self.assertEqual(ctrl.last_commanded_mode, "low")
        self.assertEqual(mode, "low")

    def test_manual_override_disengages_for_all_modes(self):
        for start_state, ambient, commanded, manual_override in [
            ("HEATING", 75, "low", "high"),
            ("HEATING", 75, "low", "fan"),
            ("RESTING", 78, "fan", "low"),
            ("RESTING", 78, "fan", "high"),
        ]:
            with self.subTest(start_state=start_state, manual_override=manual_override):
                ctrl = self._make_ctrl()
                commands = []
                send_ok = lambda m: (commands.append(m) or True)

                ctrl.step(True, "eco", 78, ambient, 100.0, send_ok)
                ctrl.step(True, "eco", 78, ambient, 120.0, send_ok)
                self.assertEqual(ctrl.state, start_state)
                self.assertEqual(ctrl.last_commanded_mode, commanded)
                commands.clear()

                # User manually presses button to another mode
                mode = ctrl.step(True, manual_override, 78, ambient, 135.0, send_ok)
                self.assertFalse(ctrl.active)
                self.assertEqual(ctrl.state, "IDLE")
                self.assertEqual(mode, manual_override)
                self.assertEqual(commands, [])  # Never fights the user!

    def test_short_cycling_protection_dwell_timer(self):
        ctrl = self._make_ctrl(min_cycle_sec=90)
        commands = []
        send_ok = lambda m: (commands.append(m) or True)

        # Takeover at t=120 -> HEATING
        ctrl.step(True, "eco", 78, 77, 100.0, send_ok)
        ctrl.step(True, "eco", 78, 77, 120.0, send_ok)
        self.assertEqual(ctrl.state, "HEATING")
        commands.clear()

        # Sensor jitters to 78 at t=150 (only 30s elapsed < 90s) -> must hold HEATING
        ctrl.step(True, "low", 78, 78, 150.0, send_ok)
        self.assertEqual(ctrl.state, "HEATING")
        self.assertEqual(commands, [])

        # At t=210 (90s elapsed) and still 78 -> switches to RESTING (fan)
        mode = ctrl.step(True, "low", 78, 78, 210.0, send_ok)
        self.assertEqual(ctrl.state, "RESTING")
        self.assertEqual(mode, "fan")
        self.assertEqual(commands, ["fan"])
        commands.clear()

        # Sensor jitters back to 77 at t=240 (only 30s in RESTING < 90s) -> must hold RESTING
        ctrl.step(True, "fan", 78, 77, 240.0, send_ok)
        self.assertEqual(ctrl.state, "RESTING")
        self.assertEqual(commands, [])

        # At t=300 (90s elapsed) and still 77 -> switches back to HEATING (low)
        mode = ctrl.step(True, "fan", 78, 77, 300.0, send_ok)
        self.assertEqual(ctrl.state, "HEATING")
        self.assertEqual(mode, "low")
        self.assertEqual(commands, ["low"])

    def test_adaptive_polling_intervals(self):
        ctrl = self._make_ctrl(poll_interval=15, poll_interval_resting=25, poll_interval_idle=45)
        self.assertEqual(ctrl.next_poll_interval(power=False), 45)
        self.assertEqual(ctrl.next_poll_interval(power=True), 45)  # IDLE

        ctrl.state = "SETTLING"
        self.assertEqual(ctrl.next_poll_interval(power=True), 15)

        ctrl.state = "HEATING"
        self.assertEqual(ctrl.next_poll_interval(power=True), 15)

        ctrl.state = "RESTING"
        self.assertEqual(ctrl.next_poll_interval(power=True), 25)


class TestStateExportsAndWatchdog(unittest.TestCase):
    def test_status_json_deduplication_ignores_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            cache = {}
            t = [1000]
            hd.export_all_state(True, "low", 78, 75, True, "HEATING", 78, cache, runtime_dir=rdir, now_fn=lambda: t[0])
            status_path = rdir / "status.json"
            first_content = status_path.read_text()
            first_inode = status_path.stat().st_ino

            # Advance time, same state -> status.json must NOT be rewritten
            t[0] = 1015
            hd.export_all_state(True, "low", 78, 75, True, "HEATING", 78, cache, runtime_dir=rdir, now_fn=lambda: t[0])
            self.assertEqual(status_path.stat().st_ino, first_inode)
            self.assertEqual(status_path.read_text(), first_content)

            # Change ambient temp -> status.json IS rewritten with new updated_at
            t[0] = 1030
            hd.export_all_state(True, "low", 78, 76, True, "HEATING", 78, cache, runtime_dir=rdir, now_fn=lambda: t[0])
            data = json.loads(status_path.read_text())
            self.assertEqual(data["ambient"], 76)
            self.assertEqual(data["updated_at"], 1030)

    def test_offline_state_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            cache = {}
            hd.export_all_state(True, "low", 78, 75, True, "HEATING", 78, cache, runtime_dir=rdir, now_fn=lambda: 1000)
            hd.export_offline_state(cache, runtime_dir=rdir, now_fn=lambda: 1060)
            self.assertEqual((rdir / "state").read_text().strip(), "OFFLINE")
            data = json.loads((rdir / "status.json").read_text())
            self.assertEqual(data["thermostat_state"], "OFFLINE")

    def test_hue_watchdog_missing_plug_cooldown_and_reboot(self):
        cfg = {
            "hue_watchdog": {
                "enabled": True,
                "bridge_host": "hue",
                "user_id": "testuser",
                "plug_name": "Heater",
                "off_seconds": 5,
                "cooldown_seconds": 600,
                "missing_plug_cooldown_seconds": 300,
            }
        }
        calls = []

        def fake_urlopen_missing(req, timeout=5):
            calls.append((req.get_method(), req.full_url))
            return FakeHTTPResponse(json.dumps({"3": {"name": "Left Speaker"}}).encode())

        # First check queries Hue bridge and sets missing_check_time
        rebooted, last_rb, last_miss = hd.trigger_hue_watchdog(
            cfg, 0.0, 0.0, now_fn=lambda: 1000.0, urlopen_fn=fake_urlopen_missing
        )
        self.assertFalse(rebooted)
        self.assertEqual(last_rb, 0.0)
        self.assertEqual(last_miss, 1000.0)
        self.assertEqual(len(calls), 1)

        # 30s later: within 300s missing-plug cooldown -> must NOT hit Hue bridge
        rebooted, last_rb, last_miss = hd.trigger_hue_watchdog(
            cfg, last_rb, last_miss, now_fn=lambda: 1030.0, urlopen_fn=fake_urlopen_missing
        )
        self.assertFalse(rebooted)
        self.assertEqual(len(calls), 1)

        # Now plug is paired and cooldown expired -> power cycles OFF then ON
        calls.clear()
        slept = []

        def fake_urlopen_present(req, timeout=5):
            calls.append((req.get_method(), req.full_url, req.data))
            if req.get_method() == "GET":
                return FakeHTTPResponse(json.dumps({"12": {"name": "Heater"}}).encode())
            return FakeHTTPResponse(b'[{"success": true}]')

        rebooted, last_rb, last_miss = hd.trigger_hue_watchdog(
            cfg, 0.0, 1000.0, now_fn=lambda: 1400.0, sleep_fn=slept.append, urlopen_fn=fake_urlopen_present
        )
        self.assertTrue(rebooted)
        self.assertEqual(last_rb, 1400.0)
        self.assertEqual(last_miss, 0.0)
        self.assertEqual(slept, [5])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][2], b'{"on": false}')
        self.assertEqual(calls[2][2], b'{"on": true}')


if __name__ == "__main__":
    unittest.main(verbosity=2)
