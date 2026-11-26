"""Quick Stop is not stuck behind a ramp wait, and a stop cannot be undone
by a target applied while it runs (no hardware: fake SDO/RPDO/monitor)."""
import os
import sys
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import can  # noqa: E402

import canopen_cia402 as co  # noqa: E402
from canopen_panel import default_eds_path  # noqa: E402
from test_canopen_safety_contract import FakeSdo  # noqa: E402


class FakeRpdo:
    def __init__(self):
        self.fields = {}

    def __getitem__(self, name):
        rpdo = self

        class Var:
            @property
            def raw(self):
                return rpdo.fields.get(name, 0)

            @raw.setter
            def raw(self, value):
                rpdo.fields[name] = value
        return Var()

    def transmit(self):
        pass


class DriveTest(unittest.TestCase):
    def setUp(self):
        self.bus = can.Bus(interface="virtual", channel="canopen-stop-priority")
        self.drive = co.Cia402Drive(self.bus, 1, default_eds_path(), max_rpm=500)
        self.sdo = FakeSdo()
        self.drive.node.sdo = self.sdo
        self.drive.read_int = lambda index, subindex=0: int(self.sdo.read(index))
        self.rpdo = FakeRpdo()
        self.drive.node.rpdo = {1: self.rpdo}
        self.requested = []
        self.drive._request_state = lambda s: self.requested.append(s) or s

    def tearDown(self):
        self.drive.communication_started = False
        self.drive._rpdo_started = False
        self.drive.monitor = None
        self.drive.close()
        self.bus.shutdown()

    def _operational(self, velocity_rpm=0.0):
        self.drive.communication_started = True
        self.drive.device_heartbeat_timeout_s = 5.0
        self.drive.monitor = types.SimpleNamespace(
            heartbeat_state=co.NMT_OPERATIONAL, last_heartbeat_s=time.monotonic(),
            velocity_rpm=lambda: velocity_rpm)

    def _interrupt_after(self, fn, delay=0.15):
        box = {}

        def run():
            try:
                box["result"] = fn()
            except BaseException as exc:      # noqa: BLE001 - reported below
                box["error"] = exc
        t = threading.Thread(target=run)
        t0 = time.monotonic()
        t.start()
        time.sleep(delay)
        self.drive.interrupt()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive(), "command did not return after interrupt()")
        box["elapsed"] = time.monotonic() - t0
        return box

    def _controlword_writes(self):
        return [v for i, v in self.sdo.writes if i == 0x6040]

    # ---- interrupt --------------------------------------------------------
    def test_interrupted_sdo_servo_off_quick_stops_itself(self):
        # Never started (no SYNC): the disable must not depend on the queued
        # Quick Stop job running (review D-1: Disconnect left it enabled).
        self.sdo.values[0x606C] = 10000           # 1000 rpm, never reaches standstill
        box = self._interrupt_after(self.drive.servo_off)
        self.assertNotIn("error", box)
        self.assertEqual(box["result"], "SWITCH ON DISABLED")
        self.assertLess(box["elapsed"], 1.0)      # not the 10 s ramp timeout
        self.assertEqual(self._controlword_writes(), [0x0002])

    def test_interrupted_rpdo_servo_off_quick_stops_itself(self):
        self._operational(velocity_rpm=800.0)
        quick = []
        self.drive._quick_stop_rpdo = lambda: quick.append(True) or "SWITCH ON DISABLED"
        box = self._interrupt_after(self.drive.servo_off)
        self.assertEqual((box.get("result"), quick), ("SWITCH ON DISABLED", [True]))
        self.assertLess(box["elapsed"], 1.0)
        self.assertEqual(self.rpdo.fields["Target velocity"], 0)

    def test_quick_stop_request_waiting_in_the_queue_is_not_lost(self):
        # Quick Stop clicked while Servo OFF was still queued (review D-3):
        # the request is pending when Servo OFF starts, so it quick-stops at
        # once instead of ramping for up to 10 s.
        self.sdo.values[0x606C] = 10000
        self.drive.interrupt()
        t0 = time.monotonic()
        self.assertEqual(self.drive.servo_off(), "SWITCH ON DISABLED")
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(self._controlword_writes(), [0x0002])

    def test_a_quick_stop_spends_the_request(self):
        self.drive.interrupt()
        self.drive.quick_stop()
        self.sdo.writes.clear()
        self.assertEqual(self.drive.servo_off(), "SWITCH ON DISABLED")   # ramps, no quick stop
        self.assertEqual(self._controlword_writes(), [0x0000])

    def test_servo_on_drops_an_unconsumed_request(self):
        self._operational()
        self.drive.interrupt()                    # its Quick Stop never ran
        self.drive.servo_on()
        quick = []
        self.drive._quick_stop_rpdo = lambda: quick.append(True) or "SWITCH ON DISABLED"
        self.drive.servo_off()                    # standstill: normal Servo OFF
        self.assertEqual(quick, [])
        self.assertIn("SWITCH ON DISABLED", self.requested)

    def _stopped_node(self, statusword):
        self.drive.monitor = types.SimpleNamespace(
            heartbeat_state=co.NMT_STOPPED, last_heartbeat_s=time.monotonic(),
            statusword=statusword, lock=threading.Lock())

    def test_quick_stop_on_a_stopped_disabled_node_reports_instead_of_timing_out(self):
        self._stopped_node(0x0040)                # SWITCH ON DISABLED before NMT STOPPED
        self.assertEqual(self.drive.quick_stop(), "NMT STOPPED")
        self.assertEqual(self.sdo.writes, [])

    def test_quick_stop_on_a_stopped_but_enabled_node_still_commands(self):
        # e.g. NMT Stop button while enabled: never skip the quick stop then.
        for statusword in (0x0627, None):
            self.sdo.writes.clear()
            self._stopped_node(statusword)
            self.drive.quick_stop()
            self.assertEqual(self._controlword_writes(), [0x0002], hex(statusword or 0))

    def test_nmt_command_forgets_the_last_heartbeat_state(self):
        self._stopped_node(0x0040)
        self.drive.nmt("PRE-OPERATIONAL")         # heartbeat still says STOPPED
        self.drive.quick_stop()
        self.assertEqual(self._controlword_writes(), [0x0002])

    def test_dead_sync_thread_sends_stops_by_sdo(self):
        self._operational(velocity_rpm=0.0)
        self.drive.sync_producer = types.SimpleNamespace(
            error="CanOperationError()", stop=lambda: None, stats=lambda: {})
        try:
            self.assertFalse(self.drive._operational())
            self.drive.quick_stop()
            self.assertEqual(self._controlword_writes(), [0x0002])
        finally:
            self.drive.sync_producer = None

    def test_close_cleans_up_after_a_half_started_communication(self):
        stopped = []
        self.drive._rpdo_started = True           # failed before communication_started
        self.drive.stop_communication = lambda: stopped.append(True) or {}
        self.drive.close()
        self.assertEqual(stopped, [True])
        self.drive._rpdo_started = False

    def test_second_stop_comm_does_nothing(self):
        self.assertEqual(self.drive.stop_communication(), {"state": "already stopped"})
        self.assertEqual(self.sdo.writes, [])

    def test_interrupted_stop_comm_quick_stops_and_still_stops_the_node(self):
        self._operational(velocity_rpm=800.0)
        self.drive._rpdo_started = True
        self.drive.device_heartbeat_timeout_s = 0.3
        quick = []
        self.drive._quick_stop_rpdo = lambda: quick.append(True) or "SWITCH ON DISABLED"
        box = self._interrupt_after(self.drive.stop_communication)
        self.assertNotIn("error", box)
        self.assertEqual(quick, [True])
        self.assertEqual(box["result"]["quickStop"], "SWITCH ON DISABLED")
        self.assertIn("nmtStopped", box["result"])
        self.assertFalse(self.drive.communication_started)

    def test_quick_stop_itself_is_not_interruptible(self):
        self.drive.interrupt()
        self.assertEqual(self.drive.quick_stop(), "SWITCH ON DISABLED")

    # ---- motion inhibit -----------------------------------------------------
    def test_non_zero_target_needs_servo_on(self):
        self._operational()
        with self.assertRaises(RuntimeError):
            self.drive.set_velocity_rpm(100)
        self.drive.set_velocity_rpm(0)            # zero is always allowed
        self.drive.servo_on()
        self.drive.set_velocity_rpm(100)
        self.assertEqual(self.rpdo.fields["Target velocity"], 1000)

    def test_inhibit_motion_refuses_targets_until_the_next_servo_on(self):
        self._operational()
        self.drive.servo_on()
        self.drive.inhibit_motion()               # Servo OFF / Quick Stop clicked
        with self.assertRaises(RuntimeError):
            self.drive.set_velocity_rpm(100)
        self.assertEqual(self.drive.target_rpm, 0.0)

    def test_every_stop_command_withdraws_motion(self):
        self.drive._quick_stop_rpdo = lambda: "SWITCH ON DISABLED"
        for command in (self.drive.servo_off, self.drive.quick_stop, self.drive.fault_reset,
                        self.drive.stop_communication):
            self._operational()
            self.drive.device_heartbeat_timeout_s = 0.3
            self.drive._rpdo_started = True
            self.drive.servo_on()
            self.assertTrue(self.drive._motion_allowed)
            command()
            self.assertFalse(self.drive._motion_allowed, command.__name__)

    def test_stop_clicked_during_servo_on_is_not_overwritten(self):
        # review D-4: servo_on finishing must not re-allow motion after a
        # GUI-thread inhibit_motion() that arrived while it ran.
        self._operational()

        def slow_state(state):
            time.sleep(0.1)
            return state
        self.drive._request_state = slow_state
        t = threading.Thread(target=self.drive.servo_on)
        t.start()
        time.sleep(0.1)
        self.drive.inhibit_motion()               # Quick Stop / Servo OFF clicked
        t.join(timeout=3.0)
        with self.assertRaises(RuntimeError):
            self.drive.set_velocity_rpm(100)


class PanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import canopen_panel
        self.mod = canopen_panel
        self.window = types.SimpleNamespace(bus=object(), canopen_network=None)
        self.panel = canopen_panel.CanopenPanel(self.window)
        self.calls = []
        self.panel.drive = types.SimpleNamespace(
            communication_started=True,
            inhibit_motion=lambda: self.calls.append("inhibit"),
            interrupt=lambda: self.calls.append("interrupt"),
            close=lambda: self.calls.append("close") or {})
        self.jobs = []
        self.panel._run = lambda title, fn, done=None, always=None: \
            self.calls.append("run " + title)
        self.warnings = []
        self._warning = canopen_panel.QMessageBox.warning
        canopen_panel.QMessageBox.warning = staticmethod(lambda *a: self.warnings.append(a[2]))

    def tearDown(self):
        self.mod.QMessageBox.warning = self._warning
        self.panel.drive = None
        self.panel.status_timer.stop()
        self.panel.worker.shutdown()
        self.panel.deleteLater()

    def test_quick_stop_inhibits_and_interrupts_before_queueing(self):
        self.panel.target_spin.setValue(300.0)
        self.panel.quick_stop()
        self.assertEqual(self.calls, ["inhibit", "interrupt", "run Quick Stop"])
        self.assertEqual(self.panel.target_spin.value(), 0.0)

    def test_servo_off_and_stop_comm_inhibit_without_interrupting(self):
        self.panel.servo_off()
        self.panel.stop_comm()
        self.assertEqual(self.calls, ["inhibit", "run Servo OFF", "inhibit", "run Stop Comm"])

    def test_nmt_stopped_result_is_logged_not_a_warning(self):
        self.panel._report_stop("Quick stop", "NMT STOPPED")
        self.assertEqual(self.warnings, [])
        self.assertIn("NMT STOPPED", self.panel.log.toPlainText())

    def test_sync_failure_stops_communication_once(self):
        sync = {"sent": 10, "minGapMs": 10, "maxGapMs": 11, "error": "CanOperationError()",
                "realtime": False}
        for _ in range(3):
            self.panel._check_sync_failure(self.panel.drive, sync)
        self.assertEqual(self.calls.count("run Stop Comm"), 1)
        self.panel._check_sync_failure(self.panel.drive, dict(sync, error=None))
        self.panel._check_sync_failure(self.panel.drive, sync)   # a new failure
        self.assertEqual(self.calls.count("run Stop Comm"), 2)

    def test_status_refresh_notices_a_dead_sync_thread(self):
        snap = {"heartbeat": co.NMT_OPERATIONAL, "heartbeatAgeS": 0.05, "statusword": 0x0627,
                "state": "OPERATION ENABLED", "modeDisplay": 3, "velocityRpm": 0.0,
                "velocitySamples": 1, "errorCode": 0, "errorRegister": 0, "pdoCounts": {},
                "emcyCount": 0}
        drive = self.panel.drive
        drive.monitor = types.SimpleNamespace(snapshot=lambda: snap, emcy_since=lambda _n: [])
        drive.target_rpm = 0.0
        drive.device_heartbeat_timeout_s = 1.0
        drive.sync_stats = lambda: {"sent": 5, "minGapMs": 10, "maxGapMs": 10,
                                    "error": "CanOperationError()", "realtime": False}
        self.panel._refresh_status()
        self.assertIn("run Stop Comm", self.calls)

    def test_shutdown_with_nothing_running_ramps_normally(self):
        self.panel.shutdown()
        self.assertEqual(self.calls, ["inhibit", "close"])
        self.assertIsNone(self.panel.drive)

    def test_shutdown_interrupts_a_running_command_before_close(self):
        self.panel.worker.busy = 1                # e.g. a Servo OFF ramp wait
        try:
            self.panel.shutdown()
        finally:
            self.panel.worker.busy = 0
        self.assertEqual(self.calls, ["inhibit", "interrupt", "close"])


if __name__ == "__main__":
    unittest.main()
