"""Host checks for the CANopen master (no hardware: python-can virtual bus)."""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import can  # noqa: E402

import canopen_cia402 as co  # noqa: E402
from canopen_panel import default_eds_path  # noqa: E402


class StatuswordTest(unittest.TestCase):
    def test_states_ignore_option_bits(self):
        self.assertEqual(co.statusword_state(0x0040), "SWITCH ON DISABLED")
        self.assertEqual(co.statusword_state(0x0240), "SWITCH ON DISABLED")
        self.assertEqual(co.statusword_state(0x0627), "OPERATION ENABLED")
        self.assertEqual(co.statusword_state(0x0008), "FAULT")


class HeartbeatConfigTest(unittest.TestCase):
    def test_master_and_device(self):
        # consumer: master node 127, 500 ms; producer 100 ms
        master, period, device_timeout = co.heartbeat_config((127 << 16) | 500, 100, 1)
        self.assertEqual(master, 127)
        self.assertAlmostEqual(period, 0.1)
        self.assertAlmostEqual(device_timeout, 1.0)

    def test_disabled_sides(self):
        self.assertEqual(co.heartbeat_config(0, 0, 1), (None, None, None))

    def test_rejects_own_node_as_master(self):
        with self.assertRaises(ValueError):
            co.heartbeat_config((1 << 16) | 500, 100, 1)


class DriveOfflineTest(unittest.TestCase):
    def setUp(self):
        self.bus = can.Bus(interface="virtual", channel="canopen-host-test")
        self.drive = co.Cia402Drive(self.bus, 1, default_eds_path(), max_rpm=500)

    def tearDown(self):
        self.drive.close()
        self.bus.shutdown()

    def test_bus_stays_open_after_close(self):
        self.drive.close()
        self.bus.send(can.Message(arbitration_id=0x123, data=b"\x01"))

    def test_send_serialised_once(self):
        send = self.bus.send
        co.serialise_bus_writes(self.bus)
        self.assertIs(self.bus.send, send)

    def test_parse_value_by_object_type(self):
        self.assertEqual(self.drive.parse_value(0x60FF, 0, "0x10"), 16)
        self.assertEqual(self.drive.parse_value(0x60FF, 0, "-100"), -100)
        self.assertEqual(self.drive.parse_value(0x100A, 0, "abc"), "abc")

    def test_velocity_refused_without_operational_and_over_limit(self):
        with self.assertRaises(ValueError):
            self.drive.set_velocity_rpm(501)
        with self.assertRaises(RuntimeError):
            self.drive.set_velocity_rpm(100)

    def test_nmt_reset_refused_while_communicating(self):
        self.drive.communication_started = True
        try:
            with self.assertRaises(RuntimeError):
                self.drive.nmt("RESET")
        finally:
            self.drive.communication_started = False


class QuietWindowTest(unittest.TestCase):
    """SDO/heartbeat sends avoid the TPDO burst after each SYNC."""
    P, LEAD = 0.010, 0.003   # window 3.0 .. 6.5 ms

    def test_inside_window_sends_now(self):
        for since in (0.003, 0.004, 0.0065):
            self.assertEqual(co.quiet_wait_s(since, self.P, self.LEAD), 0.0)

    def test_during_burst_waits_for_window(self):
        self.assertAlmostEqual(co.quiet_wait_s(0.0005, self.P, self.LEAD), 0.0025)

    def test_late_in_cycle_waits_for_next_window(self):
        self.assertAlmostEqual(co.quiet_wait_s(0.009, self.P, self.LEAD), 0.004)

    def test_stalled_sync_does_not_wait(self):
        self.assertEqual(co.quiet_wait_s(0.020, self.P, self.LEAD), 0.0)

    def test_gated_ids(self):
        self.assertTrue(co._sdo_request(0x601))
        self.assertTrue(co._heartbeat(0x77F))
        for ident in (0x080, 0x000, 0x201, 0x581):
            self.assertFalse(co._sdo_request(ident) or co._heartbeat(ident))

    def _timed(self, fn):
        t0 = time.perf_counter(); fn(); return time.perf_counter() - t0

    def test_heartbeat_waits_in_bus_send_only_while_sync_runs(self):
        bus = can.Bus(interface="virtual", channel="canopen-quiet-test")
        try:
            co.serialise_bus_writes(bus)
            hb = can.Message(arbitration_id=0x77F, data=b"\x05", is_extended_id=False)
            sdo = can.Message(arbitration_id=0x601, data=bytes(8), is_extended_id=False)
            bus._mstg_last_sync_send_started = time.perf_counter()
            self.assertLess(self._timed(lambda: bus.send(hb)), 0.002)   # no SYNC producer
            bus._mstg_sync_cycle = (self.P, self.LEAD)
            bus._mstg_last_sync_send_started = time.perf_counter()
            self.assertGreaterEqual(self._timed(lambda: bus.send(hb)), 0.0025)
            bus._mstg_last_sync_send_started = time.perf_counter()
            # SDO is not held inside bus.send: that would be under canopen's send_lock.
            self.assertLess(self._timed(lambda: bus.send(sdo)), 0.002)
        finally:
            bus.shutdown()

    def test_sdo_waits_before_the_network_send_lock(self):
        bus = can.Bus(interface="virtual", channel="canopen-quiet-sdo")
        drive = co.Cia402Drive(bus, 1, default_eds_path(), max_rpm=500)
        try:
            bus._mstg_sync_cycle = (self.P, self.LEAD)
            bus._mstg_last_sync_send_started = time.perf_counter()
            held = []
            # While the SDO request waits, the network lock must stay free.
            def probe():
                time.sleep(0.001)
                held.append(drive.network.send_lock.locked())
            t = threading.Thread(target=probe); t.start()
            elapsed = self._timed(lambda: drive.network.send_message(0x601, bytes(8)))
            t.join()
            self.assertGreaterEqual(elapsed, 0.0025)
            self.assertEqual(held, [False])
        finally:
            drive.close(); bus.shutdown()


class WriteRetryPolicyTest(unittest.TestCase):
    def test_parameters_retry_commands_do_not(self):
        for index in (0x6083, 0x6084, 0x6085, 0x60FF, 0x1017, 0x1400):
            self.assertTrue(co.write_retry_safe(index))
        for index in (0x1010, 0x1011, 0x6040, 0x2000, 0x2002, 0x5FFF):
            self.assertFalse(co.write_retry_safe(index))


if __name__ == "__main__":
    unittest.main()
