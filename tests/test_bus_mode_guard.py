"""MSTG (DBC) senders and the bootloader stay off the bus while CANopen owns it.

Builds the real MainWindow offscreen (no CAN device, nothing shown).
"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication  # noqa: E402

APP = QApplication.instance() or QApplication([])

import canopen_panel  # noqa: E402
import main_window  # noqa: E402
import main_window_logic as logic  # noqa: E402


class RecordingBus:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, msg, timeout=None):
        self.sent.append(msg.arbitration_id)

    def recv(self, timeout=None):
        return None

    def shutdown(self):
        self.closed = True


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.dialogs = []
        self._show = logic.show_message
        self._notify = logic._notify_blocked
        logic.show_message = lambda *a: None
        logic._notify_blocked = lambda _w, title, text: self.dialogs.append(title)
        self.w = main_window.MainWindow()
        self.bus = RecordingBus()
        self.w.bus = self.bus
        self.closed_drives = []
        self.w.canopen_panel.drive = types.SimpleNamespace(
            communication_started=True,
            close=lambda: self.closed_drives.append(True) or {},
            inhibit_motion=lambda: None, interrupt=lambda: None)

    def tearDown(self):
        logic.show_message = self._show
        logic._notify_blocked = self._notify
        self.w.canopen_panel.drive = None
        self.w.canopen_panel.comm_starting = False
        self.w.bus = None
        self.w.can_receiver.stop()
        self.w.canopen_panel.status_timer.stop()
        self.w.canopen_panel.worker.shutdown()
        self.w.deleteLater()

    def test_control_mode_checkbox_is_refused(self):
        self.w.vel_checkbox.setChecked(True)
        self.assertFalse(self.w.vel_checkbox.isChecked())
        self.assertFalse(self.w.send_timer.isActive())
        self.assertEqual(self.dialogs, ["MSTG sending blocked"])

    def test_multi_start_is_refused(self):
        self.w.multi_start_button.setChecked(True)
        self.assertFalse(self.w.multi_start_button.isChecked())
        self.assertFalse(self.w.multi_send_timer.isActive())
        self.assertEqual(self.w.multi_start_button.text(), "Start")

    def test_one_dialog_per_canopen_session(self):
        for _ in range(3):
            self.assertFalse(logic.send_message(self.w, "anything"))
        self.assertEqual(self.dialogs, ["MSTG sending blocked"])
        self.w.canopen_panel.drive.communication_started = False
        self.assertFalse(logic.mstg_tx_blocked(self.w))
        self.w.canopen_panel.drive.communication_started = True
        logic.mstg_tx_blocked(self.w)
        self.assertEqual(len(self.dialogs), 2)

    def test_multi_and_common_senders_send_nothing(self):
        import cantools
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.w.db_main = cantools.database.load_file(
            os.path.join(root, "dist", "CAN_MSTG_Rev.3.0_common.dbc"))
        name = "ID00_01_CMD_CTRL_VEL"
        self.w.multi_slots = [{"enabled": True, "tx_ready": True, "id": 8,
                               "tx_message_name": name}]
        self.w.multi_common_message_name = None
        logic.send_multi_messages(self.w)
        logic.send_common_message_to_ids(self.w, name, {}, [8])
        self.assertEqual(self.bus.sent, [])
        # Same calls once CANopen has stopped: the frames do go out.
        self.w.canopen_panel.drive.communication_started = False
        logic.send_multi_messages(self.w)
        logic.send_common_message_to_ids(self.w, name, {}, [8])
        self.assertEqual(self.bus.sent, [0x201, 0x201])   # = RPDO1 of node 1

    def test_scan_is_refused(self):
        logic.scan_can_bus(self.w)
        report_en = types.SimpleNamespace(signals=[], frame_id=0x01, encode=lambda d: b"")
        self.w.db_bcu = types.SimpleNamespace(get_message_by_name=lambda name: report_en)
        logic.scan_can_bus_bcu(self.w)
        logic.finish_scan_bcu(self.w)
        self.assertEqual(self.bus.sent, [])
        self.assertFalse(self.w.can_receiver.scanning)
        self.w.canopen_panel.drive.communication_started = False
        logic.finish_scan_bcu(self.w)             # the fake DBC does send
        self.assertEqual(self.bus.sent, [(17 << 6) | 0x01])

    def test_guard_holds_while_start_comm_is_still_setting_up(self):
        # PRE-OP setup talks SDO before communication_started is set.
        self.w.canopen_panel.drive.communication_started = False
        self.w.canopen_panel.comm_starting = True
        self.assertTrue(logic.mstg_tx_blocked(self.w))
        self.w.canopen_panel.comm_starting = False
        self.assertFalse(logic.mstg_tx_blocked(self.w))

    def test_start_comm_flag_clears_when_no_drive_can_be_made(self):
        panel = self.w.canopen_panel
        panel.drive = None
        self.w.bus = None                          # _ensure_drive refuses
        original = canopen_panel.QMessageBox.warning
        canopen_panel.QMessageBox.warning = staticmethod(lambda *a: None)
        try:
            panel.start_comm()
        finally:
            canopen_panel.QMessageBox.warning = original
        self.assertFalse(panel.comm_starting)

    def test_start_comm_flag_clears_on_success_and_on_failure(self):
        panel = self.w.canopen_panel
        panel.drive = None
        for fails in (False, True):
            captured = {}

            def fake_run(title, fn, done=None, always=None):
                captured.update(done=done, always=always)
            panel._run = fake_run
            panel.start_comm()
            self.assertTrue(panel.comm_starting)
            if not fails:
                captured["done"](({"state": "x"}, 0.01))
            captured["always"]()
            self.assertFalse(panel.comm_starting)

    def test_firmware_update_is_refused_before_the_file_dialog(self):
        opened = []
        original = main_window.QFileDialog.getOpenFileName
        main_window.QFileDialog.getOpenFileName = staticmethod(
            lambda *a, **k: opened.append(True) or ("", ""))
        try:
            self.w.start_bootstrap_update()
            self.w.start_normalboot_update()
        finally:
            main_window.QFileDialog.getOpenFileName = original
        self.assertEqual(opened, [])
        self.assertIsNone(self.w.state_machine)

    def test_canopen_stop_paths_are_not_guarded(self):
        jobs = []
        self.w.canopen_panel._run = lambda title, fn, done=None, always=None: jobs.append(title)
        self.w.canopen_panel.quick_stop()
        self.w.canopen_panel.servo_off()
        self.w.canopen_panel.stop_comm()
        self.assertEqual(jobs, ["Quick Stop", "Servo OFF", "Stop Comm"])

    def _start_comm_with_update(self, state, answer):
        self.w.canopen_panel.drive = None
        stopped = []
        self.w.state_machine = types.SimpleNamespace(
            is_running=True, state=state, stop=lambda: stopped.append(True))
        jobs, questions = [], []
        self.w.canopen_panel._run = lambda title, fn, done=None, always=None: jobs.append(title)
        original = canopen_panel.QMessageBox.question
        canopen_panel.QMessageBox.question = staticmethod(
            lambda *a: questions.append(a[2]) or answer)
        try:
            self.w.canopen_panel.start_comm()
        finally:
            canopen_panel.QMessageBox.question = original
        return jobs, questions, stopped

    def test_start_comm_refused_during_firmware_update(self):
        jobs, questions, stopped = self._start_comm_with_update(
            "SEND_DATA", canopen_panel.QMessageBox.No)
        self.assertEqual((jobs, len(questions), stopped), ([], 1, []))
        self.assertIsNotNone(self.w.state_machine)
        self.w.state_machine = None

    def test_stuck_firmware_update_can_be_aborted_for_start_comm(self):
        jobs, questions, stopped = self._start_comm_with_update(
            "WAIT_FOR_UPDATE_END", canopen_panel.QMessageBox.Yes)
        self.assertEqual((jobs, stopped), (["Start Comm"], [True]))
        self.assertIsNone(self.w.state_machine)

    def test_completed_update_does_not_block_start_comm(self):
        jobs, questions, _ = self._start_comm_with_update(
            "COMPLETE", canopen_panel.QMessageBox.No)
        self.assertEqual((jobs, questions), (["Start Comm"], []))
        self.w.state_machine = None

    def test_start_comm_stops_mstg_periodic_sending(self):
        self.w.canopen_panel.drive = None          # CANopen not running yet
        self.w.vel_checkbox.setChecked(True)
        self.assertTrue(self.w.send_timer.isActive())
        self.w.canopen_panel._run = lambda *a, **k: None
        self.w.canopen_panel.start_comm()
        self.assertFalse(self.w.vel_checkbox.isChecked())
        self.assertFalse(self.w.send_timer.isActive())


class DisconnectTest(unittest.TestCase):
    def setUp(self):
        self._show = logic.show_message
        logic.show_message = lambda *a: None
        self.w = main_window.MainWindow()

    def tearDown(self):
        logic.show_message = self._show
        if self.w.can_receiver.isRunning():
            self.w.can_receiver.stop()
        self.w.canopen_panel.status_timer.stop()
        self.w.canopen_panel.worker.shutdown()
        self.w.deleteLater()

    def test_failing_bus_shutdown_still_drops_the_bus(self):
        class BrokenBus(RecordingBus):
            def shutdown(self):
                raise OSError("port vanished")
        self.w.bus = BrokenBus()
        logic.disconnect_device(self.w)
        self.assertIsNone(self.w.bus)
        self.assertFalse(self.w.disconnecting)

    def test_close_stops_timers_and_receive_thread(self):
        # disconnecting=True skips disconnect_device: closeEvent itself must
        # stop the timers and the (running) receive thread.
        self.w.can_receiver.start()
        self.w.multi_send_timer.start(100)
        self.w.statemachine_timer.start(100)
        self.w.disconnecting = True
        self.w.close()
        self.w.disconnecting = False
        self.assertFalse(self.w.multi_send_timer.isActive())
        self.assertFalse(self.w.statemachine_timer.isActive())
        self.assertFalse(self.w.can_receiver.isRunning())

    def test_disconnect_stops_periodic_sending(self):
        self.w.bus = RecordingBus()
        self.w.vel_checkbox.setChecked(True)
        logic.disconnect_device(self.w)
        self.assertFalse(self.w.vel_checkbox.isChecked())
        self.assertFalse(self.w.send_timer.isActive())

    def test_message_list_click_reaches_the_moved_callbacks(self):
        from PyQt5.QtWidgets import QListWidgetItem
        calls = []
        saved = {n: getattr(logic, n) for n in
                 ("update_data_display", "update_graph_data_combo", "update_graph")}
        for name in saved:
            setattr(logic, name, lambda _w, n=name: calls.append(n))
        try:
            item = QListWidgetItem("ID00_01_CMD_CTRL_VEL")
            self.w.message_list.addItem(item)
            self.w.message_list.itemClicked.emit(item)
        finally:
            for name, fn in saved.items():
                setattr(logic, name, fn)
        self.assertEqual(self.w.current_message_name, "ID00_01_CMD_CTRL_VEL")
        # Once per click (main.py used to connect it a second time).
        self.assertEqual(calls.count("update_data_display"), 1)
        self.assertEqual(calls[:2], ["update_data_display", "update_graph_data_combo"])
        self.assertIn("update_graph", calls)


if __name__ == "__main__":
    unittest.main()
