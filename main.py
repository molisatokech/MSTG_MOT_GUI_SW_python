# main.py
import os
import sys
import time
import traceback
from pathlib import Path

import psutil
from PyQt5.QtWidgets import QApplication

from main_window import MainWindow
import main_window_logic as logic


def _prepare_runtime_environment():
    app_dir = Path(__file__).resolve().parent
    app_dir_str = str(app_dir)

    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(app_dir_str)
        except OSError:
            pass

    current_path = os.environ.get("PATH", "")
    path_entries = current_path.split(os.pathsep) if current_path else []
    if app_dir_str not in path_entries:
        os.environ["PATH"] = (
            app_dir_str if not current_path else app_dir_str + os.pathsep + current_path
        )


def _raise_process_priority():
    """Windows: realtime class as before.  macOS/Linux have no priority
    classes and raising the nice level needs root, so leave it unchanged."""
    if sys.platform != "win32":
        return
    p = psutil.Process(os.getpid())
    p.nice(psutil.REALTIME_PRIORITY_CLASS)
    print("Current process priority:", p.nice())


# Where unhandled errors are shown in the window (release builds have no
# console); set once the window exists.  At most one report per interval.
_error_sink = None
_ERROR_REPORT_INTERVAL_S = 2.0
_last_error_report = 0.0


def _log_unhandled_exception(exc_type, exc, tb):
    """PyQt5 aborts the process on an exception escaping a slot unless
    sys.excepthook is replaced.  Log it and keep running: the CAN receive
    thread handles its own errors and the CANopen master treats a stale
    heartbeat as not OPERATIONAL, so the stop paths stay usable."""
    global _last_error_report
    traceback.print_exception(exc_type, exc, tb)
    now = time.monotonic()
    if _error_sink is None or now - _last_error_report < _ERROR_REPORT_INTERVAL_S:
        return
    _last_error_report = now
    try:
        _error_sink("UNHANDLED ERROR %s: %s" % (exc_type.__name__, exc))
    except Exception:
        traceback.print_exc()


def _show_error_in_window(window, text):
    window.statusBar().showMessage(text, 10000)
    window.canopen_panel._log(text)


if __name__ == "__main__":
    sys.excepthook = _log_unhandled_exception
    _prepare_runtime_environment()
    app = QApplication(sys.argv)
    window = MainWindow()
    _error_sink = lambda text: _show_error_in_window(window, text)  # noqa: E731
    _raise_process_priority()

    # 로직 함수들을 메인 윈도우 클래스에 연결
    window.connect_device = lambda: logic.connect_device(window)
    window.disconnect_device = lambda: logic.disconnect_device(window)
    window.load_dbc_file = lambda: logic.load_dbc_file(window)
    window.show_message = lambda title, message: logic.show_message(
        window, title, message
    )
    window.scan_can_bus = lambda: logic.scan_can_bus(window)
    window.finish_scan = lambda: logic.finish_scan(window)
    window.update_message = lambda: logic.update_message(window)
    window.send_message = lambda message_name: logic.send_message(window, message_name)
    window.control_mode_changed = lambda: logic.control_mode_changed(window)
    window.send_messages = lambda: logic.send_messages(window)
    window.send_messages_containing = lambda keyword: logic.send_messages_containing(
        window, keyword
    )
    window.update_data_display = lambda: logic.update_data_display(window)
    window.update_data_fields = lambda decoded_data: logic.update_data_fields(
        window, decoded_data
    )
    window.update_message_list = lambda: logic.update_message_list(window)
    window.update_graph_data_combo = lambda: logic.update_graph_data_combo(window)
    window.update_graph = lambda: logic.update_graph(window)
    window.toggle_time_axis = lambda: logic.toggle_time_axis(window)
    window.clear_graph = lambda: logic.clear_graph(window)
    window.toggle_auto_scale = lambda: logic.toggle_auto_scale(window)

    window.message_list.itemClicked.connect(
        lambda item: logic.select_message(window, item)
    )

    window.show()
    sys.exit(app.exec_())
