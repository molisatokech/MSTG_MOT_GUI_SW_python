"""CAN receive thread and MSTG send error handling (no hardware, no window)."""
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import can  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

import can_receiver  # noqa: E402
import main_window_logic as logic  # noqa: E402

APP = QApplication.instance() or QApplication([])


def _msg(ident):
    return can.Message(arbitration_id=ident, data=b"\x01", is_extended_id=False)


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.window = types.SimpleNamespace(bus=None, canopen_network=None, active_tab="single")
        self.rx = can_receiver.CANReceiver(self.window)
        self.emitted = []
        self.rx.message_received.connect(self.emitted.append)

    def test_frames_are_queued_only_while_capturing(self):
        self.rx._dispatch(_msg(0x041))
        self.assertEqual(self.rx.queue_size(), 0)
        self.rx.set_capture(True)
        self.rx._dispatch(_msg(0x042))
        self.assertEqual(self.rx.get_message().arbitration_id, 0x042)
        self.rx._dispatch(_msg(0x043))
        self.rx.set_capture(False)                 # leaves an empty queue
        self.assertIsNone(self.rx.get_message())

    def test_capture_starts_empty(self):
        self.rx.add_message(_msg(0x041))
        self.rx.set_capture(True)
        self.assertEqual(self.rx.queue_size(), 0)

    def test_canopen_tab_skips_the_gui_signal_but_feeds_the_network(self):
        notified = []
        self.window.canopen_network = types.SimpleNamespace(
            notify=lambda *a: notified.append(a[0]))
        self.window.active_tab = "canopen"
        self.rx._dispatch(_msg(0x181))
        APP.processEvents()
        self.assertEqual(notified, [0x181])
        self.assertEqual(self.emitted, [])
        self.window.active_tab = "single"
        self.rx._dispatch(_msg(0x181))
        APP.processEvents()
        self.assertEqual(len(self.emitted), 1)

    def test_network_error_does_not_escape(self):
        def boom(*_a):
            raise RuntimeError("bad frame")
        self.window.canopen_network = types.SimpleNamespace(notify=boom)
        self.rx._dispatch(_msg(0x181))             # must not raise


class _FlakyBus:
    """recv raises a few times (unplugged adapter), then delivers frames."""

    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    def recv(self, timeout=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise OSError("device not configured")
        time.sleep(timeout or 0)
        return _msg(0x181)


class ReceiveLoopTest(unittest.TestCase):
    def test_recv_errors_back_off_report_once_and_recover(self):
        window = types.SimpleNamespace(bus=_FlakyBus(failures=3), canopen_network=None,
                                       active_tab="canopen")
        rx = can_receiver.CANReceiver(window)
        errors = []
        rx.receive_error.connect(errors.append)
        notified = []
        window.canopen_network = types.SimpleNamespace(notify=lambda *a: notified.append(a[0]))
        rx.start()
        deadline = time.monotonic() + 3.0
        while not notified and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.01)
        rx.stop()
        APP.processEvents()
        self.assertTrue(notified, "receive loop did not recover")
        self.assertEqual(window.bus.failures, 3)
        # 3 errors with 0.1 s back-off: not a busy loop, one report.
        self.assertEqual(len(errors), 1)


class _AlwaysFailingBus:
    def __init__(self):
        self.calls = 0

    def recv(self, timeout=None):
        self.calls += 1
        raise OSError("device not configured")


class ReceiveBackoffTest(unittest.TestCase):
    def test_persistent_error_is_not_a_busy_loop(self):
        window = types.SimpleNamespace(bus=_AlwaysFailingBus(), canopen_network=None,
                                       active_tab="single")
        rx = can_receiver.CANReceiver(window)
        rx.start()
        time.sleep(0.35)
        rx.stop()
        # 0.1 s back-off: about 4 attempts in 0.35 s, not thousands.
        self.assertLessEqual(window.bus.calls, 6)


class BootloaderCaptureTest(unittest.TestCase):
    def test_update_captures_frames_only_while_it_runs(self):
        import tempfile
        from bootloader_update import StateMachine
        rx = can_receiver.CANReceiver(types.SimpleNamespace(bus=None))
        rx.add_message(_msg(0x041))                # backlog from before the update
        window = types.SimpleNamespace(can_receiver=rx, progress_dialog=None, debug_output=False)
        with tempfile.NamedTemporaryFile("w", suffix=".hex", delete=False) as f:
            f.write(":00000001FF\n")
        try:
            sm = StateMachine(window, f.name)
        finally:
            os.unlink(f.name)
        self.assertTrue(rx.capture)
        self.assertEqual(rx.queue_size(), 0)
        sm.stop()
        self.assertFalse(rx.capture)


class MstgSendMessageTest(unittest.TestCase):
    def test_send_error_in_send_message_does_not_raise(self):
        import cantools
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        db = cantools.database.load_file(os.path.join(root, "dist", "CAN_MSTG_Rev.3.0_common.dbc"))

        class DeadBus:
            def send(self, msg, timeout=None):
                raise can.CanOperationError("adapter gone")

        logic.show_message, original = (lambda *a: None), logic.show_message
        try:
            window = types.SimpleNamespace(
                bus=DeadBus(), db=db, id_input=types.SimpleNamespace(text=lambda: "1"),
                message_data_dicts={1: {}}, send_timer=_Timer(), multi_send_timer=_Timer(),
                pos_checkbox=_Box(False), vel_checkbox=_Box(True), torq_checkbox=_Box(False))
            self.assertFalse(logic.send_message(window, "ID00_01_CMD_CTRL_VEL"))
        finally:
            logic.show_message = original
        self.assertFalse(window.vel_checkbox.isChecked())
        self.assertFalse(window.send_timer.active)


class _Box:
    def __init__(self, checked):
        self._checked = checked

    def isChecked(self):
        return self._checked

    def setChecked(self, value):
        self._checked = value


class _Timer:
    def __init__(self):
        self.active = True

    def stop(self):
        self.active = False


class MstgSendErrorTest(unittest.TestCase):
    def test_send_error_stops_periodic_sending_instead_of_raising(self):
        shown = []
        logic.show_message, original = (lambda *a: shown.append(a)), logic.show_message
        try:
            window = types.SimpleNamespace(
                bus=object(), send_timer=_Timer(), multi_send_timer=_Timer(),
                pos_checkbox=_Box(False), vel_checkbox=_Box(True), torq_checkbox=_Box(False),
                multi_start_button=_Box(True))
            for _ in range(2):
                logic._mstg_send_failed(window, can.CanOperationError("adapter gone"))
        finally:
            logic.show_message = original
        self.assertFalse(window.vel_checkbox.isChecked())
        self.assertFalse(window.multi_start_button.isChecked())
        self.assertFalse(window.send_timer.active or window.multi_send_timer.active)
        self.assertEqual(len(shown), 1)            # one dialog per connection


if __name__ == "__main__":
    unittest.main()
