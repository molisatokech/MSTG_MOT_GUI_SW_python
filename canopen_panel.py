"""CANopen tab: CiA 402 profile-velocity control, status, graph and SDO access.

Uses the CAN device the top bar connected (same bus, same receive thread);
see canopen_cia402.py for the protocol sequence.  Every blocking call runs
on one worker thread so the window never freezes during SDO round trips.
"""
from __future__ import annotations

import os
import sys
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import canopen
import pyqtgraph as pg
from PyQt5.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFontDatabase
from PyQt5.QtWidgets import (
    QCheckBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QSizePolicy, QSpinBox, QSplitter, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

import main_window_logic as logic
from canopen_cia402 import (
    NMT_NAMES, NMT_OPERATIONAL, Cia402Drive,
)

EDS_NAME = "TRBO_CiA402_Profile_Velocity_Device.eds"
GRAPH_WINDOW_S = 30.0
# Disconnect waits this long for the safe stop (ramp, disable, NMT STOPPED).
SHUTDOWN_TIMEOUT_S = 15.0
# CiA 402 states with the power stage off: a stop command that ends
# anywhere else did not stop the drive.
DISABLED_STATES = frozenset({"SWITCH ON DISABLED", "READY TO SWITCH ON",
                             "NOT READY TO SWITCH ON"})


def default_eds_path() -> str:
    """Bundled EDS (next to the sources, or inside the frozen executable)."""
    bases = [os.path.dirname(os.path.abspath(__file__))]
    if getattr(sys, "frozen", False):
        bases.insert(0, os.path.dirname(sys.executable))
    for base in bases:
        candidate = os.path.join(base, "eds", EDS_NAME)
        if os.path.isfile(candidate):
            return candidate
    return os.path.join(bases[-1], "eds", EDS_NAME)


class _Worker(QObject):
    """Runs blocking drive calls in order on one background thread."""

    finished = pyqtSignal(object, object, object)  # callback, result, error text

    def __init__(self):
        super().__init__()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="canopen-gui")
        self.finished.connect(self._deliver)
        self.busy = 0

    def submit(self, fn, callback=None):
        self.busy += 1

        def job():
            try:
                result, error = fn(), None
            except Exception as exc:  # reported in the GUI thread
                result, error = None, "%s: %s" % (type(exc).__name__, exc)
                traceback.print_exc()
            self.finished.emit(callback, result, error)
        return self._pool.submit(job)

    def _deliver(self, callback, result, error):
        self.busy -= 1
        if callback is not None:
            callback(result, error)

    def shutdown(self):
        self._pool.shutdown(wait=True)


class CanopenPanel(QWidget):
    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.drive: Cia402Drive | None = None
        self._drive_key = None
        # True from the Start Comm click until its job has finished: the
        # PRE-OP setup already talks SDO before communication_started is set,
        # so the MSTG/bootloader guard must hold the bus from here.
        self.comm_starting = False
        self._sync_failure_handled = False
        self.worker = _Worker()
        self.od = None
        self._emcy_shown = 0
        self._t0 = time.monotonic()
        self._t = deque()
        self._actual = deque()
        self._target = deque()
        self._last_sample_count = -1
        self._last_hb = None
        self._build_ui()
        self._load_od(self.eds_input.text())
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self._refresh_status)
        self.status_timer.start(50)
        self._set_comm_ui(False)
        receiver = getattr(main_window, "can_receiver", None)
        if receiver is not None:
            receiver.receive_error.connect(
                lambda text: self._log("CAN receive error: %s (heartbeat/TPDO not updating)" % text))

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QVBoxLayout(self)

        conn = QGroupBox("CANopen master")
        cl = QHBoxLayout(conn)
        cl.addWidget(QLabel("Node ID:"))
        self.node_spin = QSpinBox()
        self.node_spin.setRange(1, 127)
        self.node_spin.setValue(1)
        cl.addWidget(self.node_spin)
        cl.addWidget(QLabel("EDS:"))
        self.eds_input = QLineEdit(default_eds_path())
        self.eds_input.setMinimumWidth(260)
        self.eds_input.editingFinished.connect(lambda: self._load_od(self.eds_input.text()))
        cl.addWidget(self.eds_input, 1)
        browse = QPushButton("…")
        browse.setFixedWidth(30)
        browse.clicked.connect(self._browse_eds)
        cl.addWidget(browse)
        cl.addWidget(QLabel("Max |rpm|:"))
        self.max_rpm_spin = QSpinBox()
        # GUI-side guard only; the drive's own limits (VelMaxLimit, 607F) apply.
        self.max_rpm_spin.setRange(10, 30000)
        self.max_rpm_spin.setSingleStep(100)
        self.max_rpm_spin.setValue(6000)
        self.max_rpm_spin.valueChanged.connect(self._on_max_rpm_changed)
        cl.addWidget(self.max_rpm_spin)
        self.identity_button = QPushButton("Read Identity")
        self.identity_button.clicked.connect(self.read_identity)
        cl.addWidget(self.identity_button)
        self.start_button = QPushButton("Start Comm")
        self.start_button.setToolTip("PRE-OP setup, master heartbeat and SYNC, then NMT OPERATIONAL (shaft stays disabled)")
        self.start_button.clicked.connect(self.start_comm)
        cl.addWidget(self.start_button)
        self.stop_button = QPushButton("Stop Comm")
        self.stop_button.setToolTip("Zero speed, disable, NMT STOPPED, then stop SYNC and heartbeat")
        self.stop_button.clicked.connect(self.stop_comm)
        cl.addWidget(self.stop_button)
        root.addWidget(conn)

        nmt = QHBoxLayout()
        nmt.addWidget(QLabel("NMT:"))
        self.nmt_buttons = []
        for label, state in (("Pre-Op", "PRE-OPERATIONAL"), ("Stop", "STOPPED"),
                             ("Reset Comm", "RESET COMMUNICATION"), ("Reset Node", "RESET")):
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, s=state: self.send_nmt(s))
            nmt.addWidget(b)
            self.nmt_buttons.append(b)
        nmt.addStretch(1)
        root.addLayout(nmt)

        splitter = QSplitter(Qt.Horizontal)
        root.addWidget(splitter, 1)

        # Left: drive control + status + EMCY
        left = QWidget()
        ll = QVBoxLayout(left)
        drive = QGroupBox("CiA 402 drive (Profile Velocity)")
        dl = QGridLayout(drive)
        self.servo_on_button = QPushButton("Servo ON")
        self.servo_on_button.clicked.connect(self.servo_on)
        self.servo_off_button = QPushButton("Servo OFF")
        self.servo_off_button.clicked.connect(self.servo_off)
        self.quick_stop_button = QPushButton("Quick Stop")
        self.quick_stop_button.clicked.connect(self.quick_stop)
        self.fault_reset_button = QPushButton("Fault Reset")
        self.fault_reset_button.clicked.connect(self.fault_reset)
        dl.addWidget(self.servo_on_button, 0, 0)
        dl.addWidget(self.servo_off_button, 0, 1)
        dl.addWidget(self.quick_stop_button, 0, 2)
        dl.addWidget(self.fault_reset_button, 0, 3)
        dl.addWidget(QLabel("Target rpm:"), 1, 0)
        self.target_spin = QDoubleSpinBox()
        self.target_spin.setDecimals(1)
        self.target_spin.setSingleStep(50)
        self.target_spin.setRange(-self.max_rpm_spin.value(), self.max_rpm_spin.value())
        self.target_spin.setKeyboardTracking(False)
        self.target_spin.setToolTip("Enter applies the target")
        # Enter in the number box applies at once (same as the Apply button).
        self.target_spin.installEventFilter(self)
        dl.addWidget(self.target_spin, 1, 1)
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(lambda: self.set_target(self.target_spin.value()))
        dl.addWidget(self.apply_button, 1, 2)
        self.zero_button = QPushButton("0 rpm")
        self.zero_button.clicked.connect(lambda: self.set_target(0.0))
        dl.addWidget(self.zero_button, 1, 3)
        self.live_check = QCheckBox("Apply on change")
        self.live_check.setToolTip("Send the target as soon as the spin box value changes")
        self.target_spin.valueChanged.connect(self._on_target_changed)
        dl.addWidget(self.live_check, 2, 1, 1, 2)
        ll.addWidget(drive)

        status = QGroupBox("Status")
        sf = QFormLayout(status)
        # macOS style right-aligns labels and centres the form; keep both left
        # so the values sit next to their names.
        sf.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        sf.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        sf.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        fixed_font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        self.status_labels = {}
        for key, text in (("nmt", "NMT"), ("state", "CiA 402 state"),
                          ("statusword", "Statusword 6041"), ("mode", "Mode display 6061"),
                          ("actual", "Actual velocity"), ("target", "Target velocity"),
                          ("error", "Error code 603F"), ("register", "Error register 1001"),
                          ("sync", "SYNC"), ("pdo", "TPDO count")):
            label = QLabel("-")
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            # Fixed-pitch digits and a width that ignores the text, so the
            # layout does not shift as values update every 50 ms.
            label.setFont(fixed_font)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setMinimumWidth(180)
            sf.addRow(text + ":", label)
            self.status_labels[key] = label
        ll.addWidget(status)

        log_box = QGroupBox("Log / EMCY")
        lb = QVBoxLayout(log_box)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        lb.addWidget(self.log)
        ll.addWidget(log_box, 1)
        splitter.addWidget(left)

        # Middle: velocity graph
        self.plot = pg.PlotWidget()
        self.plot.setBackground("w")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.setLabel("left", "Velocity", units="rpm")
        self.plot.getAxis("left").enableAutoSIPrefix(False)  # no "mrpm" near zero
        self.plot.setLabel("bottom", "Time", units="s")
        self.plot.addLegend()
        self.actual_curve = self.plot.plot(pen=pg.mkPen("#1f77b4", width=2), name="actual")
        self.target_curve = self.plot.plot(pen=pg.mkPen("#d62728", width=1, style=Qt.DashLine),
                                           name="target")
        splitter.addWidget(self.plot)

        # Right: object dictionary + SDO
        right = QWidget()
        rl = QVBoxLayout(right)
        self.od_filter = QLineEdit()
        self.od_filter.setPlaceholderText("Filter objects (name or index)")
        self.od_filter.textChanged.connect(self._filter_od)
        rl.addWidget(self.od_filter)
        self.od_tree = QTreeWidget()
        self.od_tree.setHeaderLabels(["Index", "Name", "Type", "Access"])
        self.od_tree.itemClicked.connect(self._on_od_clicked)
        rl.addWidget(self.od_tree, 1)
        sdo = QGroupBox("SDO")
        sg = QGridLayout(sdo)
        sg.addWidget(QLabel("Index"), 0, 0)
        self.sdo_index = QLineEdit("0x6041")
        sg.addWidget(self.sdo_index, 0, 1)
        sg.addWidget(QLabel("Sub"), 0, 2)
        self.sdo_sub = QLineEdit("0")
        self.sdo_sub.setMaximumWidth(50)
        sg.addWidget(self.sdo_sub, 0, 3)
        sg.addWidget(QLabel("Value"), 1, 0)
        self.sdo_value = QLineEdit()
        sg.addWidget(self.sdo_value, 1, 1, 1, 3)
        self.sdo_read_button = QPushButton("Read")
        self.sdo_read_button.clicked.connect(self.sdo_read)
        sg.addWidget(self.sdo_read_button, 2, 1)
        self.sdo_write_button = QPushButton("Write")
        self.sdo_write_button.clicked.connect(self.sdo_write)
        sg.addWidget(self.sdo_write_button, 2, 3)
        self.sdo_info = QLabel("")
        self.sdo_info.setWordWrap(True)
        self.sdo_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        sg.addWidget(self.sdo_info, 3, 0, 1, 4)
        rl.addWidget(sdo)
        splitter.addWidget(right)
        splitter.setSizes([380, 520, 420])

    # ------------------------------------------------------------- helpers
    def _log(self, text: str):
        self.log.appendPlainText(time.strftime("%H:%M:%S ") + text)

    def _bus(self):
        return getattr(self.main_window, "bus", None)

    def _ensure_drive(self) -> Cia402Drive:
        bus = self._bus()
        if bus is None:
            raise RuntimeError("connect a CAN device first")
        key = (id(bus), self.node_spin.value(), self.eds_input.text())
        if self.drive is not None and self._drive_key != key:
            if self.drive.communication_started:
                raise RuntimeError("stop communication before changing node, EDS or device")
            self._detach_drive()
        if self.drive is None:
            self.drive = Cia402Drive(bus, self.node_spin.value(), self.eds_input.text(),
                                     max_rpm=self.max_rpm_spin.value())
            self._drive_key = key
            self._emcy_shown = 0
            self.main_window.canopen_network = self.drive.network
        return self.drive

    def _detach_drive(self):
        drive, self.drive = self.drive, None
        self.main_window.canopen_network = None
        if drive is not None:
            try:
                drive.close()
            except Exception as exc:
                self._log("detach: %s" % exc)

    def _run(self, title, fn, done=None, always=None):
        """Create/reuse the drive in the GUI thread, run fn(drive) on the worker.

        ``done(result)`` runs on success only, ``always()`` in every case."""
        try:
            drive = self._ensure_drive()
        except Exception as exc:
            if always is not None:
                always()
            QMessageBox.warning(self, "CANopen", str(exc))
            return

        def callback(result, error):
            if always is not None:
                always()
            if error:
                if "No SDO response" in error:
                    error += ("\n\nA node in NMT STOPPED does not answer SDO: "
                              "press NMT Pre-Op (or Read Identity) first.")
                self._log("%s failed: %s" % (title, error))
                QMessageBox.warning(self, "CANopen: " + title, error)
            elif done is not None:
                done(result)
            self._set_comm_ui(bool(self.drive and self.drive.communication_started))
        self.worker.submit(lambda: fn(drive), callback)

    def _set_comm_ui(self, started: bool):
        connected = self._bus() is not None
        self.start_button.setEnabled(connected and not started)
        self.stop_button.setEnabled(started)
        for b in (self.servo_on_button, self.apply_button, self.zero_button):
            b.setEnabled(started)
        # Stopping must always be possible: by SDO when the drive is not
        # OPERATIONAL (never started, or it fell to PRE-OP while enabled).
        self.servo_off_button.setEnabled(connected)
        self.quick_stop_button.setEnabled(connected)
        for b in self.nmt_buttons:
            b.setEnabled(connected and not started)
        self.node_spin.setEnabled(not started)
        self.eds_input.setEnabled(not started)
        self.identity_button.setEnabled(connected)
        self.fault_reset_button.setEnabled(connected)
        self.sdo_read_button.setEnabled(connected)
        self.sdo_write_button.setEnabled(connected)

    def on_bus_changed(self):
        """Top bar connected or disconnected the CAN device."""
        self._set_comm_ui(bool(self.drive and self.drive.communication_started))

    # ------------------------------------------------------------- actions
    def read_identity(self):
        def done(info):
            parts = []
            for key in ("deviceType", "vendorId", "productCode", "revision", "serial"):
                if key in info:
                    parts.append("%s=0x%08X" % (key, info[key]))
            if "softwareVersion" in info:
                parts.append("sw=%s" % info["softwareVersion"])
            if "state" in info:
                parts.append("state=%s (0x%04X)" % (info["state"], info["statusword"]))
            if "errorRegister" in info:
                parts.append("1001=0x%02X" % info["errorRegister"])
            self._log("Identity: " + ", ".join(parts) if parts else "Identity: no SDO response")
        self._run("Read Identity", lambda d: d.identity(), done)

    def start_comm(self):
        if logic.bootloader_running(self.main_window):
            # The update may also be stuck waiting for a lost final response.
            answer = QMessageBox.question(
                self, "CANopen",
                "A firmware update is running on this bus (or waiting for the "
                "drive's final response).\n\nAbort the update and start CANopen?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
            logic.abort_bootloader(self.main_window)
        # MSTG DBC frames must not share the bus with an active CANopen master.
        logic.stop_mstg_periodic(self.main_window)
        self.main_window._mstg_blocked_shown = False   # one notice per session
        self.comm_starting = True
        self._clear_graph()
        self._log("Start communication …")

        def job(drive):
            snap = drive.start_communication()
            # Read here, not in the callback: Disconnect may have dropped
            # self.drive by the time the callback runs.
            return snap, drive.sync_period_s

        def started(result):
            snap, period_s = result
            self._log("NMT OPERATIONAL, SYNC %.0f ms, state %s" % (period_s * 1e3, snap.get("state")))
        self._run("Start Comm", job, started, always=self._comm_start_finished)

    def _comm_start_finished(self):
        self.comm_starting = False

    def _hold_motion(self, interrupt=False):
        """In the GUI thread, before the stop job is queued: no new target
        from now on and, for Quick Stop, cut the running ramp wait short."""
        self.target_spin.blockSignals(True)
        self.target_spin.setValue(0.0)
        self.target_spin.blockSignals(False)
        drive = self.drive
        if drive is not None:
            drive.inhibit_motion()
            if interrupt:
                drive.interrupt()

    def stop_comm(self):
        self._hold_motion()
        self._log("Stop communication …")
        self._run("Stop Comm", lambda d: d.stop_communication(),
                  lambda r: self._log("Stopped: %s" % r))

    def send_nmt(self, state):
        self._run("NMT " + state, lambda d: d.nmt(state),
                  lambda _r: self._log("NMT command: " + state))

    def servo_on(self):
        self.target_spin.blockSignals(True)
        self.target_spin.setValue(0.0)
        self.target_spin.blockSignals(False)
        self._run("Servo ON", lambda d: d.servo_on(), lambda s: self._log("Servo ON: " + s))

    def _report_stop(self, title, state):
        if state in DISABLED_STATES:
            self._log("%s: %s" % (title, state))
            return
        if state == "NMT STOPPED":
            # Typically right after Stop Comm, which disabled the drive first.
            self._log("%s: node is in NMT STOPPED and accepts no command" % title)
            return
        if state == "FAULT":
            text = "%s: drive is in FAULT (power stage off); see EMCY, then Fault Reset." % title
        else:
            text = "%s: drive did not reach a disabled state (now %s)." % (title, state)
        self._log("WARNING: " + text)
        QMessageBox.warning(self, "CANopen: " + title, text)

    def servo_off(self):
        self._hold_motion()
        self._run("Servo OFF", lambda d: d.servo_off(),
                  lambda s: self._report_stop("Servo OFF", s))

    def quick_stop(self):
        self._hold_motion(interrupt=True)
        self._run("Quick Stop", lambda d: d.quick_stop(),
                  lambda s: self._report_stop("Quick stop", s))

    def fault_reset(self):
        self._run("Fault Reset", lambda d: d.fault_reset(), lambda s: self._log("Fault reset: " + s))

    def set_target(self, rpm):
        if self.drive is None or not self.drive.communication_started:
            return
        try:
            self.drive.set_velocity_rpm(float(rpm))  # RPDO value only: non-blocking
        except Exception as exc:
            QMessageBox.warning(self, "CANopen", str(exc))

    def eventFilter(self, obj, event):
        if (obj is self.target_spin and event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)):
            self.target_spin.interpretText()
            self.set_target(self.target_spin.value())
            return True
        return super().eventFilter(obj, event)

    def _on_target_changed(self, value):
        if self.live_check.isChecked():
            self.set_target(value)

    def _on_max_rpm_changed(self, value):
        self.target_spin.setRange(-value, value)
        if self.drive is not None:
            self.drive.max_rpm = float(value)

    # ------------------------------------------------------------------ SDO
    def _sdo_address(self):
        return int(self.sdo_index.text(), 0), int(self.sdo_sub.text() or "0", 0)

    def sdo_read(self):
        try:
            index, sub = self._sdo_address()
        except ValueError:
            QMessageBox.warning(self, "SDO", "index/sub must be numbers (0x.. allowed)")
            return

        def done(result):
            value, data = result
            text = ("0x%X (%d)" % (value, value)) if isinstance(value, int) else str(value)
            self.sdo_value.setText(str(value))
            self.sdo_info.setText("0x%04X:%02X = %s  [%s]" % (index, sub, text, data.hex()))
            self._log("SDO read 0x%04X:%02X = %s" % (index, sub, text))
        self._run("SDO read", lambda d: d.read_raw(index, sub), done)

    def sdo_write(self):
        try:
            index, sub = self._sdo_address()
            drive = self._ensure_drive()
            value = drive.parse_value(index, sub, self.sdo_value.text())
        except Exception as exc:
            QMessageBox.warning(self, "SDO", str(exc))
            return
        answer = QMessageBox.question(
            self, "SDO write", "Write %r to 0x%04X:%02X?\n(RAM only unless you write a store command)"
            % (value, index, sub))
        if answer != QMessageBox.Yes:
            return
        self._run("SDO write", lambda d: d.write_raw(index, sub, value),
                  lambda _r: self._log("SDO write 0x%04X:%02X = %r" % (index, sub, value)))

    # --------------------------------------------------------- object tree
    def _browse_eds(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open EDS", os.path.dirname(self.eds_input.text()),
                                              "EDS files (*.eds);;All files (*)")
        if path:
            self.eds_input.setText(path)
            self._load_od(path)

    def _load_od(self, path):
        self.od_tree.clear()
        self.od = None
        if not os.path.isfile(path):
            self._log("EDS not found: %s" % path)
            return
        try:
            self.od = canopen.import_od(path)
        except Exception as exc:
            self._log("EDS load failed: %s" % exc)
            return
        for obj in self.od.values():
            if isinstance(obj, canopen.objectdictionary.ODVariable):
                item = self._od_item("0x%04X" % obj.index, obj, obj.index, 0)
            else:
                item = QTreeWidgetItem(["0x%04X" % obj.index, obj.name, "", ""])
                item.setData(0, Qt.UserRole, (obj.index, 0))
                for sub in obj.values():
                    item.addChild(self._od_item("  :%02X" % sub.subindex, sub, obj.index, sub.subindex))
            self.od_tree.addTopLevelItem(item)
        self.od_tree.resizeColumnToContents(0)
        self._filter_od(self.od_filter.text())

    @staticmethod
    def _od_item(label, var, index, sub):
        item = QTreeWidgetItem([label, var.name, "0x%04X" % var.data_type, var.access_type])
        item.setData(0, Qt.UserRole, (index, sub))
        return item

    def _filter_od(self, text):
        text = text.strip().lower()
        for i in range(self.od_tree.topLevelItemCount()):
            item = self.od_tree.topLevelItem(i)
            hay = (item.text(0) + " " + item.text(1)).lower()
            child_hit = any(text in item.child(j).text(1).lower() for j in range(item.childCount()))
            item.setHidden(bool(text) and text not in hay and not child_hit)

    def _on_od_clicked(self, item, _column):
        index, sub = item.data(0, Qt.UserRole)
        self.sdo_index.setText("0x%04X" % index)
        self.sdo_sub.setText(str(sub))
        if item.text(2):
            self.sdo_info.setText("%s  type %s  access %s" % (item.text(1), item.text(2), item.text(3)))

    # -------------------------------------------------------------- status
    def _clear_graph(self):
        self._t0 = time.monotonic()
        self._t.clear()
        self._actual.clear()
        self._target.clear()

    def _refresh_status(self):
        drive = self.drive
        if drive is None or drive.monitor is None:
            return
        snap = drive.monitor.snapshot()
        lab = self.status_labels
        hb = snap["heartbeat"]
        if (drive.communication_started and self._last_hb == NMT_OPERATIONAL
                and hb is not None and hb != NMT_OPERATIONAL):
            self._log("WARNING: drive left OPERATIONAL (now %s); check EMCY. "
                      "Stop Comm, then Start Comm to resume." % NMT_NAMES.get(hb, "0x%02X" % hb))
        self._last_hb = hb
        if hb is None:
            lab["nmt"].setText("-")
        else:
            # Same limit as Cia402Drive._operational().
            limit = drive.device_heartbeat_timeout_s or 1.0
            stale = snap["heartbeatAgeS"] is not None and snap["heartbeatAgeS"] > limit
            lab["nmt"].setText(NMT_NAMES.get(hb, "0x%02X" % hb) + ("  (heartbeat lost)" if stale else ""))
        sw = snap["statusword"]
        # TPDOs stop outside OPERATIONAL: the PDO fields are then the last
        # values received, not the drive's present state.
        stale = hb is not None and hb != NMT_OPERATIONAL
        for key in ("state", "statusword", "mode", "actual"):
            lab[key].setStyleSheet("color: gray" if stale else "")
        lab["state"].setText((snap["state"] or "-") + ("  (last TPDO)" if stale else ""))
        lab["statusword"].setText("-" if sw is None else "0x%04X" % sw)
        lab["mode"].setText("-" if snap["modeDisplay"] is None else str(snap["modeDisplay"]))
        actual = snap["velocityRpm"]
        lab["actual"].setText("-" if actual is None else "%+8.1f rpm" % actual)
        lab["target"].setText("%+8.1f rpm" % drive.target_rpm)
        lab["error"].setText("-" if snap["errorCode"] is None else "0x%04X" % snap["errorCode"])
        reg = snap["errorRegister"]
        lab["register"].setText("-" if reg is None else "0x%02X" % reg)
        lab["register"].setStyleSheet("color: red" if reg else "")
        sync = drive.sync_stats()
        lab["sync"].setText("off" if sync is None else "%d sent, gap %s–%s ms%s" % (
            sync["sent"], sync["minGapMs"], sync["maxGapMs"],
            ("  ERROR " + sync["error"]) if sync["error"] else ""))
        lab["pdo"].setText(", ".join("0x%03X:%d" % kv for kv in sorted(snap["pdoCounts"].items())))
        self._check_sync_failure(drive, sync)

        for event in drive.monitor.emcy_since(self._emcy_shown):
            self._emcy_shown += 1
            self._log("EMCY code 0x%04X reg 0x%02X bit 0x%02X raw %s"
                      % (event["code"], event["register"], event["errorBit"], event["raw"]))

        if actual is not None and snap["velocitySamples"] != self._last_sample_count:
            self._last_sample_count = snap["velocitySamples"]
            now = time.monotonic() - self._t0
            self._t.append(now)
            self._actual.append(actual)
            self._target.append(drive.target_rpm)
            while self._t and now - self._t[0] > GRAPH_WINDOW_S:
                self._t.popleft()
                self._actual.popleft()
                self._target.popleft()
            if self.isVisible():
                self.actual_curve.setData(list(self._t), list(self._actual))
                self.target_curve.setData(list(self._t), list(self._target))

    # ------------------------------------------------------------ shutdown
    def _check_sync_failure(self, drive, sync):
        """The SYNC thread ends on a send error and the drive then stops on
        its own; take the master down cleanly too (once), instead of leaving
        the heartbeat running with only a label showing the error."""
        if not (drive.communication_started and sync and sync["error"]):
            self._sync_failure_handled = False
            return
        if self._sync_failure_handled:
            return
        self._sync_failure_handled = True
        self._log("WARNING: SYNC stopped (%s); the drive stops on its own. "
                  "Stopping communication." % sync["error"])
        self.stop_comm()

    def shutdown(self):
        """Safe stop and detach before the CAN device is closed (blocking).

        The network stays attached to the receive thread until close() has
        finished: the stop sequence needs the heartbeat and TPDO feedback.
        A command already running (e.g. a Servo OFF ramp wait) is turned
        into a quick stop so close() is not queued behind it; with nothing
        running, close() ramps down as usual."""
        self.status_timer.stop()
        drive = self.drive
        if drive is not None:
            drive.inhibit_motion()
            if self.worker.busy:
                drive.interrupt()
            future = self.worker.submit(lambda: drive.close())
            try:
                future.result(timeout=SHUTDOWN_TIMEOUT_S)
            except Exception as exc:
                print("CANopen shutdown:", exc)
            self.drive = None
            self.main_window.canopen_network = None
        self.status_timer.start(50)
