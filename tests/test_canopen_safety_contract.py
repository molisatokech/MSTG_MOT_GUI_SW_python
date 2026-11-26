"""Safety contract of the CANopen master, pinned before any refactoring.

* Servo OFF and Quick Stop work outside NMT OPERATIONAL: they go by SDO
  (0x60FF target, 0x6040 controlword), never by the cyclic RPDO.
* When the SYNC producer fails it stops for good: no retry, no further SYNC,
  so the drive's SYNC consumer times out and the drive stops itself.
* The CANopen tab keeps Servo OFF and Quick Stop enabled whenever a CAN
  device is connected, whether or not communication was started.

No hardware: a fake SDO stands in for the drive; python-can virtual bus.
"""
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import can  # noqa: E402

import canopen_cia402 as co  # noqa: E402
from canopen_panel import default_eds_path  # noqa: E402

SWITCH_ON_DISABLED = 0x0040


class _FakeVariable:
    def __init__(self, sdo, index):
        self._sdo, self._index = sdo, index

    @property
    def raw(self):
        return self._sdo.read(self._index)

    @raw.setter
    def raw(self, value):
        self._sdo.write(self._index, value)


class FakeSdo:
    """Records SDO writes; a disable or quick-stop command lands in
    SWITCH ON DISABLED at once and the shaft reads standstill."""

    def __init__(self):
        self.writes = []
        self.values = {0x6041: 0x0027, 0x606C: 0, 0x1001: 0}

    def __getitem__(self, index):
        return _FakeVariable(self, index)

    def write(self, index, value):
        self.writes.append((index, value))
        self.values[index] = value
        if index == 0x6040 and value in (0x0000, 0x0002):
            self.values[0x6041] = SWITCH_ON_DISABLED

    def read(self, index):
        return self.values.get(index, 0)


class NonOperationalStopTest(unittest.TestCase):
    def setUp(self):
        self.bus = can.Bus(interface="virtual", channel="canopen-safety-contract")
        self.drive = co.Cia402Drive(self.bus, 1, default_eds_path(), max_rpm=500)
        self.sdo = FakeSdo()
        self.drive.node.sdo = self.sdo
        self.drive.read_int = lambda index, subindex=0: int(self.sdo.read(index))
        self.rpdo_sent = []
        self.drive.node.rpdo[1].transmit = lambda: self.rpdo_sent.append(True)

    def tearDown(self):
        self.drive.communication_started = False
        self.drive.monitor = None
        self.drive.close()
        self.bus.shutdown()

    def _fell_out_of_operational(self):
        # Started, but the heartbeat now reports PRE-OPERATIONAL.
        self.drive.communication_started = True
        self.drive.monitor = types.SimpleNamespace(heartbeat_state=co.NMT_PRE_OPERATIONAL)

    def _controlword_writes(self):
        return [value for index, value in self.sdo.writes if index == 0x6040]

    def test_servo_off_never_started_goes_by_sdo(self):
        self.assertEqual(self.drive.servo_off(), "SWITCH ON DISABLED")
        self.assertEqual(self.sdo.writes[0], (0x60FF, 0))   # zero target first
        self.assertEqual(self._controlword_writes(), [0x0000])
        self.assertEqual(self.rpdo_sent, [])

    def test_servo_off_after_leaving_operational_goes_by_sdo(self):
        self._fell_out_of_operational()
        self.assertEqual(self.drive.servo_off(), "SWITCH ON DISABLED")
        self.assertIn((0x60FF, 0), self.sdo.writes)
        self.assertEqual(self._controlword_writes(), [0x0000])

    def test_quick_stop_never_started_goes_by_sdo(self):
        self.assertEqual(self.drive.quick_stop(), "SWITCH ON DISABLED")
        self.assertEqual(self._controlword_writes(), [0x0002])
        self.assertEqual(self.rpdo_sent, [])

    def test_quick_stop_after_leaving_operational_goes_by_sdo(self):
        self._fell_out_of_operational()
        self.assertEqual(self.drive.quick_stop(), "SWITCH ON DISABLED")
        self.assertEqual(self._controlword_writes(), [0x0002])

    def test_servo_off_reports_fault_without_disabling(self):
        self.sdo.values[0x6041] = 0x0008   # FAULT
        self.assertEqual(self.drive.servo_off(), "FAULT")
        self.assertEqual(self._controlword_writes(), [])

    @unittest.expectedFailure
    def test_stale_operational_heartbeat_falls_back_to_sdo(self):
        """Known gap (review 2026-11-26): _operational() ignores the
        heartbeat age, so a lost heartbeat or a dead receive thread leaves
        0x05 in place and the stop goes by RPDO with no SDO fallback.
        Remove expectedFailure once _operational() checks the age."""
        self.drive.communication_started = True
        self.drive.device_heartbeat_timeout_s = 1.0
        self.drive.monitor = types.SimpleNamespace(
            heartbeat_state=co.NMT_OPERATIONAL,
            last_heartbeat_s=time.monotonic() - 10.0)
        self.assertFalse(self.drive._operational())

class _FailingNetwork:
    def __init__(self, fail_after):
        self.bus = types.SimpleNamespace()
        self.fail_after = fail_after
        self.calls = 0

    def send_message(self, can_id, data, remote=False):
        self.calls += 1
        if self.calls > self.fail_after:
            raise can.CanOperationError("adapter gone")


class SyncProducerFailStopTest(unittest.TestCase):
    PERIOD = 0.010

    def _run_until_dead(self, producer):
        producer.start()
        try:
            producer._thread.join(timeout=2.0)
            self.assertFalse(producer._thread.is_alive(), "SYNC thread kept running")
        finally:
            producer.stop()

    def test_send_error_ends_sync_without_retry(self):
        network = _FailingNetwork(fail_after=3)
        producer = co.NonBunchingSyncProducer(network, self.PERIOD)
        self._run_until_dead(producer)
        self.assertEqual(network.calls, 4)          # 3 sent, 1 failed, none after
        stats = producer.stats()
        self.assertEqual(stats["sent"], 3)
        self.assertIn("adapter gone", stats["error"])
        time.sleep(3 * self.PERIOD)
        self.assertEqual(network.calls, 4)

    def test_rpdo_error_ends_sync_before_the_next_sync(self):
        network = _FailingNetwork(fail_after=10 ** 6)
        calls = []

        def before_sync():
            calls.append(True)
            if len(calls) == 2:
                raise can.CanOperationError("rpdo lost")
        producer = co.NonBunchingSyncProducer(network, self.PERIOD, before_sync)
        self._run_until_dead(producer)
        self.assertEqual(network.calls, 1)          # no SYNC after the failed RPDO
        self.assertIn("rpdo lost", producer.stats()["error"])

    def test_stop_restores_switch_interval(self):
        before = sys.getswitchinterval()
        producer = co.NonBunchingSyncProducer(_FailingNetwork(10 ** 6), self.PERIOD)
        producer.start()
        producer.stop()
        self.assertEqual(sys.getswitchinterval(), before)
        self.assertIsNone(producer.network.bus._mstg_sync_cycle)


class PanelStopButtonsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from canopen_panel import CanopenPanel
        self.window = types.SimpleNamespace(bus=None, canopen_network=None)
        self.panel = CanopenPanel(self.window)

    def tearDown(self):
        self.panel.status_timer.stop()
        self.panel.worker.shutdown()
        self.panel.deleteLater()

    def test_stop_buttons_follow_the_connection_not_the_comm_state(self):
        self.window.bus = object()
        for started in (False, True):
            self.panel._set_comm_ui(started)
            self.assertTrue(self.panel.servo_off_button.isEnabled())
            self.assertTrue(self.panel.quick_stop_button.isEnabled())
            self.assertTrue(self.panel.fault_reset_button.isEnabled())

    def test_drive_buttons_need_started_comm(self):
        self.window.bus = object()
        self.panel._set_comm_ui(False)
        for b in (self.panel.servo_on_button, self.panel.apply_button, self.panel.zero_button):
            self.assertFalse(b.isEnabled())


if __name__ == "__main__":
    unittest.main()
