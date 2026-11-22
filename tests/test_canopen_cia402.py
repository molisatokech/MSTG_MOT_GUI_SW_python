"""Host checks for the CANopen master (no hardware: python-can virtual bus)."""
import os
import sys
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


if __name__ == "__main__":
    unittest.main()
