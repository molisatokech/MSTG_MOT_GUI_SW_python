import sys
import can
import os
import json
import main_window_logic as logic
import pyqtgraph as pg
import time
from collections import deque
from app_version import get_display_version
from PyQt5.QtWidgets import QMainWindow, QFileDialog, QMessageBox, QLabel
from PyQt5.QtWidgets import QLineEdit, QPushButton, QVBoxLayout, QHBoxLayout
from PyQt5.QtWidgets import QGridLayout, QScrollArea, QComboBox, QCheckBox
from PyQt5.QtWidgets import QListWidget, QListWidgetItem, QGroupBox, QWidget
from PyQt5.QtWidgets import QProgressDialog, QSplitter
from PyQt5.QtWidgets import QTabWidget, QSizePolicy, QCompleter
from PyQt5.QtWidgets import QFormLayout
from PyQt5.QtWidgets import QSpinBox
from PyQt5.QtCore import QTimer, Qt
from can_receiver import CANReceiver
from bootloader_update import ProgressThread, StateMachine
from PyQt5.QtGui import QIcon
from custom_viewbox import ZoomableViewBox
from canopen_panel import CanopenPanel
from can_adapter import (
    CAN_DEVICE_OPTIONS,
    default_channel,
    detect_canable_slcan_channels,
    serial_port_placeholder,
)


def get_application_resource_dir():
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.db = None
        self.db_filename = ""

        # Separate DBC contexts (policy: Single/Multi use main, BCU uses bcu).
        self.db_main = None
        self.db_main_filename = ""
        self.message_data_main = {}
        self.uses_adjusted_id_main = False

        self.db_bcu = None
        self.db_bcu_filename = ""
        self.message_data_bcu = {}
        self.uses_adjusted_id_bcu = False

        self._single_like_state = {
            "main": {"current_message_name": None, "graph1": "None", "graph2": "None"},
            "bcu": {"current_message_name": None, "graph1": "None", "graph2": "None"},
        }
        self.message_data = {}
        self.bus = None
        # Set while the CANopen tab has a drive attached; CANReceiver feeds
        # every received frame to it (one reader per CAN port).
        self.canopen_network = None
        self.graph_data = {}
        self.pause_time_axis = False
        self.time_axis_timer = QTimer()
        self.message_data_dicts = {i: {} for i in range(32)}
        self.current_message_name = None
        self.debug_output = False
        self.mouse_pressed = False
        self.disconnecting = False
        self.can_receiver = CANReceiver(self)
        self.can_receiver.message_received.connect(self.handle_received_message)
        self.can_receiver.start()
        self.bus = None
        self.state_machine = None
        self.progress_thread = None
        self.update_in_progress = False
        self.progress_dialog = None
        self.uses_adjusted_id = False
        self.graph_plot_items = {}  # 시그널별 PlotDataItem 객체 저장용
        self.graph_start_time = None  # 상대 시간 기준 (0부터 시작)
        self.pause_can_updates = False

        self.active_tab = "single"
        self.single_graph_active = True
        self.multi_graph_active = False

        self.multi_slots = []
        self._multi_active_slot_index = None
        self._multi_common_values = {}
        self.multi_common_message_name = None
        self.multi_auto_width_enabled = False

        self.initUI()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.multi_auto_width_enabled and getattr(self, "multi_cards_scroll", None):
            self._apply_multi_auto_width()

    def _set_control_mode_exclusive(self, source_checkbox, checked: bool):
        if not checked:
            return

        other_checkboxes = [self.pos_checkbox, self.vel_checkbox, self.torq_checkbox]
        for checkbox in other_checkboxes:
            if checkbox is source_checkbox:
                continue
            checkbox.blockSignals(True)
            checkbox.setChecked(False)
            checkbox.blockSignals(False)

    def initUI(self):
        application_path = get_application_resource_dir()

        self.setWindowTitle(f"MSTG Drive module control SW Rev {get_display_version()}")
        icon_path = os.path.join(application_path, "HL.ico")
        self.setWindowIcon(QIcon(icon_path))

        central_widget = QWidget()
        main_layout = QVBoxLayout()

        self.setup_top_bar(main_layout)
        self.setup_tabs(main_layout)
        self.setCentralWidget(central_widget)
        central_widget.setLayout(main_layout)

        self.send_timer = QTimer()
        self.send_timer.timeout.connect(lambda: logic.send_messages(self))

        self.multi_send_timer = QTimer()
        self.multi_send_timer.timeout.connect(lambda: logic.send_multi_messages(self))

        self.statemachine_timer = QTimer()
        self.statemachine_timer.timeout.connect(self.run_next_state)

    def setup_tabs(self, layout):
        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self.on_tab_changed)

        # Shared panel used by Single/BCU tabs (same UI, different behavior).
        self.single_like_panel = QWidget()
        single_like_layout = QVBoxLayout()
        single_like_layout.setContentsMargins(0, 0, 0, 0)
        self.single_like_panel.setLayout(single_like_layout)
        self.setup_main_panel(single_like_layout)

        self.single_tab = QWidget()
        self.single_tab_layout = QVBoxLayout()
        self.single_tab_layout.setContentsMargins(0, 0, 0, 0)
        self.single_tab.setLayout(self.single_tab_layout)
        self.single_tab_layout.addWidget(self.single_like_panel)
        self.tabs.addTab(self.single_tab, "Single")

        self.multi_tab = QWidget()
        multi_layout = QVBoxLayout()
        self.multi_tab.setLayout(multi_layout)
        self.setup_multi_panel(multi_layout)
        self.tabs.addTab(self.multi_tab, "Multi")

        self.bcu_tab = QWidget()
        self.bcu_tab_layout = QVBoxLayout()
        self.bcu_tab_layout.setContentsMargins(0, 0, 0, 0)
        self.bcu_tab.setLayout(self.bcu_tab_layout)
        self.tabs.addTab(self.bcu_tab, "BCU")

        self.canopen_panel = CanopenPanel(self)
        self.tabs.addTab(self.canopen_panel, "CANopen")

        layout.addWidget(self.tabs)

    def _single_like_context_key_for_tab(self, tab_name: str) -> str:
        return "bcu" if tab_name == "bcu" else "main"

    def _save_single_like_state(self, context_key: str):
        if context_key not in getattr(self, "_single_like_state", {}):
            return
        self._single_like_state[context_key]["current_message_name"] = getattr(
            self, "current_message_name", None
        )
        if hasattr(self, "graph_data_combo"):
            self._single_like_state[context_key]["graph1"] = self.graph_data_combo.currentText()
        if hasattr(self, "graph_data_combo2"):
            self._single_like_state[context_key]["graph2"] = self.graph_data_combo2.currentText()

    def _apply_single_like_state(self, context_key: str):
        state = (getattr(self, "_single_like_state", {}) or {}).get(context_key) or {}

        if hasattr(self, "graph_data_combo") and state.get("graph1"):
            self.graph_data_combo.setCurrentText(state.get("graph1"))
        if hasattr(self, "graph_data_combo2") and state.get("graph2"):
            self.graph_data_combo2.setCurrentText(state.get("graph2"))

        name = state.get("current_message_name")
        if name and isinstance(getattr(self, "message_data", None), dict) and name in self.message_data:
            self.current_message_name = name
            if hasattr(self, "message_list"):
                matches = self.message_list.findItems(name, Qt.MatchExactly)
                if matches:
                    self.message_list.setCurrentItem(matches[0])
        else:
            self.current_message_name = None

    def _set_active_dbc_context(self, context_key: str):
        if context_key == "bcu":
            self.db = getattr(self, "db_bcu", None)
            self.db_filename = getattr(self, "db_bcu_filename", "") or ""
            self.message_data = getattr(self, "message_data_bcu", {}) or {}
            self.uses_adjusted_id = bool(getattr(self, "uses_adjusted_id_bcu", False))
        else:
            self.db = getattr(self, "db_main", None)
            self.db_filename = getattr(self, "db_main_filename", "") or ""
            self.message_data = getattr(self, "message_data_main", {}) or {}
            self.uses_adjusted_id = bool(getattr(self, "uses_adjusted_id_main", False))

        if hasattr(self, "message_list"):
            logic.update_message_list(self)
        if hasattr(self, "graph_data_combo") and hasattr(self, "graph_data_combo2"):
            logic.update_graph_data_combo(self)

        if hasattr(self, "data_layout"):
            while self.data_layout.count():
                child = self.data_layout.takeAt(0)
                widget = child.widget()
                if widget is not None:
                    widget.deleteLater()

        self._apply_single_like_state(context_key)

    def on_tab_changed(self, index: int):
        prev_tab = getattr(self, "active_tab", "single")
        self._save_single_like_state(self._single_like_context_key_for_tab(prev_tab))

        label = self.tabs.tabText(index).lower()
        if "multi" in label:
            self.active_tab = "multi"
        elif "canopen" in label:
            self.active_tab = "canopen"
        elif "bcu" in label:
            self.active_tab = "bcu"
        else:
            self.active_tab = "single"

        self.single_graph_active = self.active_tab in ("single", "bcu")
        self.multi_graph_active = self.active_tab == "multi"

        # Policy: stop periodic multi sending when Multi tab becomes inactive.
        if prev_tab == "multi" and self.active_tab != "multi":
            if hasattr(self, "multi_start_button") and self.multi_start_button.isChecked():
                self.multi_start_button.blockSignals(True)
                self.multi_start_button.setChecked(False)
                self.multi_start_button.blockSignals(False)
            if hasattr(self, "multi_send_timer"):
                self.multi_send_timer.stop()
            if hasattr(self, "multi_start_button"):
                self.multi_start_button.setText("Start")

        # Switch active DBC context (Single/Multi => main, BCU => bcu).
        self._set_active_dbc_context(self._single_like_context_key_for_tab(self.active_tab))

        if self.active_tab in ("single", "bcu"):
            self._move_single_like_panel_to_active_tab()
            self._apply_single_like_mode_ui()

        if self.single_graph_active:
            logic.update_graph(self)
        if self.multi_graph_active:
            self.refresh_multi_graphs()

        # Policy: flush app internal RX queue on tab switch.
        try:
            self.can_receiver.flush()
        except Exception:
            pass

    def _move_single_like_panel_to_active_tab(self):
        if not hasattr(self, "single_like_panel"):
            return
        target_layout = (
            self.single_tab_layout if self.active_tab == "single" else self.bcu_tab_layout
        )
        if self.single_like_panel.parent() is target_layout.parentWidget():
            return

        # Detach and reattach.
        self.single_like_panel.setParent(None)
        target_layout.addWidget(self.single_like_panel)

    def _apply_single_like_mode_ui(self):
        is_bcu = self.active_tab == "bcu"
        if hasattr(self, "bootstrap_update_button"):
            self.bootstrap_update_button.setVisible(not is_bcu)
        if hasattr(self, "normal_fw_update_button"):
            self.normal_fw_update_button.setVisible(not is_bcu)
        if hasattr(self, "pos_checkbox"):
            self.pos_checkbox.setVisible(not is_bcu)
        if hasattr(self, "vel_checkbox"):
            self.vel_checkbox.setVisible(not is_bcu)
        if hasattr(self, "torq_checkbox"):
            self.torq_checkbox.setVisible(not is_bcu)

        if is_bcu:
            logic.stop_mstg_periodic(self)

    def setup_top_bar(self, layout):
        top_layout = QHBoxLayout()

        self.device_combo = QComboBox()
        for label, interface in CAN_DEVICE_OPTIONS:
            self.device_combo.addItem(label, interface)
        top_layout.addWidget(QLabel("CAN Device:"))
        top_layout.addWidget(self.device_combo)

        self.channel_label = QLabel("Channel:")
        self.channel_input = QLineEdit("0")
        self.channel_input.setMinimumWidth(95)
        top_layout.addWidget(self.channel_label)
        top_layout.addWidget(self.channel_input)

        self.bitrate_combo = QComboBox()
        self.bitrate_combo.addItems(["125000", "250000", "500000", "1000000"])
        self.bitrate_combo.setCurrentText("1000000")
        top_layout.addWidget(QLabel("Baudrate:"))
        top_layout.addWidget(self.bitrate_combo)

        self.slcan_baudrate_label = QLabel("Serial Baud:")
        self.slcan_baudrate_combo = QComboBox()
        self.slcan_baudrate_combo.addItems(
            ["115200", "460800", "921600", "1000000", "2000000"]
        )
        self.slcan_baudrate_combo.setCurrentText("1000000")
        top_layout.addWidget(self.slcan_baudrate_label)
        top_layout.addWidget(self.slcan_baudrate_combo)

        self.detect_canable_button = QPushButton("Detect CANable")
        self.detect_canable_button.clicked.connect(self._detect_canable)
        top_layout.addWidget(self.detect_canable_button)

        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(lambda: logic.connect_device(self))
        top_layout.addWidget(self.connect_button)

        self.disconnect_button = QPushButton("Disconnect")
        self.disconnect_button.clicked.connect(lambda: logic.disconnect_device(self))
        top_layout.addWidget(self.disconnect_button)

        self.device_combo.currentIndexChanged.connect(self._on_can_device_changed)
        self._on_can_device_changed()

        layout.addLayout(top_layout)

    def _selected_can_interface(self):
        return self.device_combo.currentData() or self.device_combo.currentText()

    def _on_can_device_changed(self):
        interface = str(self._selected_can_interface())
        is_slcan = interface == "slcan"

        self.slcan_baudrate_label.setVisible(is_slcan)
        self.slcan_baudrate_combo.setVisible(is_slcan)
        self.detect_canable_button.setVisible(is_slcan)

        self.channel_input.setText(default_channel(interface))
        if is_slcan:
            self.channel_input.setPlaceholderText(serial_port_placeholder())
            self._detect_canable(show_result=False)
        elif interface == "gs_usb":
            self.channel_input.setPlaceholderText("USB device index, e.g. 0")
        else:
            self.channel_input.setPlaceholderText("CAN interface channel")

    def _detect_canable(self, checked=False, show_result=True):
        del checked
        channels = detect_canable_slcan_channels()
        if channels:
            self.channel_input.setText(channels[0])
            self.channel_input.setToolTip("Detected CANable ports: " + ", ".join(channels))
            return channels[0]
        self.channel_input.setToolTip("")
        if show_result:
            QMessageBox.warning(
                self,
                "CANable Detection",
                "No CANable SLCAN serial port was detected.",
            )
        return None

    def setup_multi_panel(self, layout):
        top = QHBoxLayout()

        top.addWidget(QLabel("Period (ms):"))
        self.multi_period_ms = QSpinBox()
        self.multi_period_ms.setRange(1, 1000)
        self.multi_period_ms.setValue(10)
        self.multi_period_ms.valueChanged.connect(self._on_multi_period_changed)
        top.addWidget(self.multi_period_ms)

        self.multi_start_button = QPushButton("Start")
        self.multi_start_button.setCheckable(True)
        self.multi_start_button.toggled.connect(self._toggle_multi_sending)
        top.addWidget(self.multi_start_button)

        self.multi_add_slot_button = QPushButton("+ Add Slot")
        self.multi_add_slot_button.clicked.connect(self.add_multi_slot)
        top.addWidget(self.multi_add_slot_button)

        self.multi_load_dbc_button = QPushButton("Load DBC File")
        self.multi_load_dbc_button.clicked.connect(lambda: logic.load_dbc_file(self))
        top.addWidget(self.multi_load_dbc_button)

        self.multi_save_template_button = QPushButton("Save Template")
        self.multi_save_template_button.clicked.connect(self.save_multi_template)
        top.addWidget(self.multi_save_template_button)

        self.multi_load_template_button = QPushButton("Load Template")
        self.multi_load_template_button.clicked.connect(self.load_multi_template)
        top.addWidget(self.multi_load_template_button)

        self.multi_auto_width_button = QPushButton("Auto Width")
        self.multi_auto_width_button.setCheckable(True)
        self.multi_auto_width_button.toggled.connect(self._toggle_multi_auto_width)
        top.addWidget(self.multi_auto_width_button)

        top.addStretch(1)
        layout.addLayout(top)

        self.multi_common_group = QGroupBox("Common (send once to all slot IDs)")
        common_layout = QVBoxLayout()
        common_row = QHBoxLayout()
        common_row.addWidget(QLabel("Message:"))
        self.multi_common_message_combo = QComboBox()
        self.multi_common_message_combo.setEditable(True)
        self.multi_common_message_combo.setInsertPolicy(QComboBox.NoInsert)
        self.multi_common_message_combo.activated[str].connect(
            lambda text: self._multi_common_set_message(text)
        )
        self.multi_common_message_combo.lineEdit().editingFinished.connect(
            self._multi_common_message_edit_finished
        )
        common_row.addWidget(self.multi_common_message_combo, 1)

        self.multi_common_send_button = QPushButton("Send")
        self.multi_common_send_button.clicked.connect(self._multi_common_send)
        common_row.addWidget(self.multi_common_send_button)
        common_layout.addLayout(common_row)

        self.multi_common_signals_container = QWidget()
        self.multi_common_signals_form = QFormLayout()
        self.multi_common_signals_container.setLayout(self.multi_common_signals_form)
        self.multi_common_signals_scroll = QScrollArea()
        self.multi_common_signals_scroll.setWidgetResizable(True)
        self.multi_common_signals_scroll.setWidget(self.multi_common_signals_container)
        self.multi_common_signals_scroll.setMinimumHeight(120)
        common_layout.addWidget(self.multi_common_signals_scroll)

        self.multi_common_group.setLayout(common_layout)

        self.multi_cards_container = QWidget()
        self.multi_cards_layout = QHBoxLayout()
        self.multi_cards_layout.setContentsMargins(0, 0, 0, 0)
        self.multi_cards_layout.setSpacing(10)
        self.multi_cards_container.setLayout(self.multi_cards_layout)

        self.multi_cards_scroll = QScrollArea()
        self.multi_cards_scroll.setWidgetResizable(True)
        self.multi_cards_scroll.setWidget(self.multi_cards_container)
        self.multi_cards_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.multi_cards_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.multi_vertical_splitter = QSplitter(Qt.Vertical)
        self.multi_vertical_splitter.addWidget(self.multi_common_group)
        self.multi_vertical_splitter.addWidget(self.multi_cards_scroll)
        self.multi_vertical_splitter.setSizes([220, 600])
        layout.addWidget(self.multi_vertical_splitter)

        self._multi_message_names = []
        self._multi_message_name_set = set()

        self.add_multi_slot()

    def _setup_multi_browser(self):
        layout = QVBoxLayout()
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search:"))
        self.multi_search = QLineEdit()
        self.multi_search.textChanged.connect(self.refresh_multi_message_list)
        search_row.addWidget(self.multi_search)
        layout.addLayout(search_row)

        self.multi_message_list = QListWidget()
        self.multi_message_list.itemClicked.connect(self._on_multi_message_chosen)
        layout.addWidget(self.multi_message_list)
        self.multi_browser.setLayout(layout)

    def _setup_multi_editor(self):
        layout = QVBoxLayout()
        header = QHBoxLayout()
        self.multi_back_button = QPushButton("← Back")
        self.multi_back_button.clicked.connect(
            lambda: self.multi_stack.setCurrentWidget(self.multi_browser)
        )
        header.addWidget(self.multi_back_button)
        self.multi_editor_title = QLabel("Message")
        header.addWidget(self.multi_editor_title)
        header.addStretch(1)
        layout.addLayout(header)

        self.multi_editor_form_container = QWidget()
        self.multi_editor_form_layout = QFormLayout()
        self.multi_editor_form_container.setLayout(self.multi_editor_form_layout)
        self.multi_editor_scroll = QScrollArea()
        self.multi_editor_scroll.setWidgetResizable(True)
        self.multi_editor_scroll.setWidget(self.multi_editor_form_container)
        layout.addWidget(self.multi_editor_scroll)

        self.multi_editor.setLayout(layout)

    def _on_multi_period_changed(self, value: int):
        self.multi_send_timer.setInterval(value)

    def _toggle_multi_sending(self, checked: bool):
        if checked and logic.mstg_tx_blocked(self):
            return  # the button was unchecked again, which stopped the timer
        if checked:
            self.multi_start_button.setText("Stop")
            self.multi_send_timer.start(self.multi_period_ms.value())
        else:
            self.multi_start_button.setText("Start")
            self.multi_send_timer.stop()

    def _rebuild_multi_cards(self):
        while self.multi_cards_layout.count():
            item = self.multi_cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

        for idx, slot in enumerate(self.multi_slots):
            card = self._create_multi_slot_card(idx, slot)
            self.multi_cards_layout.addWidget(card)

        self.multi_cards_layout.addStretch(1)
        self.multi_add_slot_button.setEnabled(len(self.multi_slots) < 8)

        self.refresh_multi_message_list()
        if self.multi_graph_active:
            self.refresh_multi_graphs()
        if self.multi_auto_width_enabled:
            self._apply_multi_auto_width()

    def _create_multi_slot_card(self, slot_index: int, slot: dict):
        group = QGroupBox(f"Slot {slot_index + 1}")
        group.setMinimumWidth(360)
        group_layout = QVBoxLayout()

        splitter = QSplitter(Qt.Vertical)

        plot = pg.PlotWidget()
        plot.setMinimumHeight(120)
        plot.setBackground("w")
        plot.showGrid(x=True, y=True, alpha=0.3)
        curve = plot.plot(pen=pg.mkPen(color=(0, 120, 215), width=1))
        splitter.addWidget(plot)

        controls = QWidget()
        controls_layout = QVBoxLayout()
        controls_layout.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        enable_cb = QCheckBox("Enable")
        enable_cb.setChecked(bool(slot.get("enabled", True)))
        enable_cb.toggled.connect(
            lambda checked, i=slot_index: self._multi_set_slot_enabled(i, checked)
        )
        row.addWidget(enable_cb)

        row.addWidget(QLabel("ID:"))
        id_spin = QSpinBox()
        id_spin.setRange(1, 31)
        id_spin.setValue(int(slot.get("id", 1)))
        id_spin.valueChanged.connect(lambda v, i=slot_index: self._multi_set_slot_id(i, v))
        row.addWidget(id_spin)

        delete_btn = QPushButton("-")
        delete_btn.clicked.connect(lambda _, i=slot_index: self._multi_delete_slot(i))
        row.addWidget(delete_btn)
        row.addStretch(1)
        controls_layout.addLayout(row)

        tx_row = QHBoxLayout()
        tx_row.addWidget(QLabel("TX Msg:"))
        tx_message_combo = QComboBox()
        tx_message_combo.setEditable(True)
        tx_message_combo.setInsertPolicy(QComboBox.NoInsert)
        tx_message_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tx_message_combo.activated[str].connect(
            lambda text, i=slot_index: self._multi_set_slot_tx_message(i, text)
        )
        tx_message_combo.lineEdit().editingFinished.connect(
            lambda i=slot_index: self._multi_tx_message_edit_finished(i)
        )
        tx_row.addWidget(tx_message_combo, 1)
        tx_apply_btn = QPushButton("Update")
        tx_apply_btn.clicked.connect(lambda _, i=slot_index: self._multi_apply_slot_tx(i))
        tx_row.addWidget(tx_apply_btn)
        controls_layout.addLayout(tx_row)

        graph_row = QHBoxLayout()
        graph_row.addWidget(QLabel("Graph:"))
        graph_item_combo = QComboBox()
        graph_item_combo.setEditable(True)
        graph_item_combo.setInsertPolicy(QComboBox.NoInsert)
        graph_item_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        graph_item_combo.activated[str].connect(
            lambda text, i=slot_index: self._multi_set_slot_graph_item(i, text)
        )
        graph_item_combo.currentTextChanged.connect(
            lambda text, i=slot_index: self._multi_graph_item_text_changed(i, text)
        )
        graph_item_combo.lineEdit().editingFinished.connect(
            lambda i=slot_index: self._multi_graph_item_edit_finished(i)
        )
        graph_row.addWidget(graph_item_combo, 1)
        controls_layout.addLayout(graph_row)

        signals_container = QWidget()
        signals_form = QFormLayout()
        signals_container.setLayout(signals_form)

        signals_scroll = QScrollArea()
        signals_scroll.setWidgetResizable(True)
        signals_scroll.setWidget(signals_container)
        signals_scroll.setMinimumHeight(160)
        controls_layout.addWidget(signals_scroll)

        controls.setLayout(controls_layout)
        splitter.addWidget(controls)
        splitter.setSizes([180, 360])

        group_layout.addWidget(splitter)
        group.setLayout(group_layout)

        slot["_ui"] = {
            "group": group,
            "curve": curve,
            "tx_message_combo": tx_message_combo,
            "tx_apply_btn": tx_apply_btn,
            "graph_item_combo": graph_item_combo,
            "signals_form": signals_form,
            "signal_fields": {},
        }

        if self.db_main is not None and slot.get("tx_message_name"):
            self._multi_rebuild_slot_tx_ui(slot_index)
        if self.db_main is not None and slot.get("graph_message_name") and slot.get("graph_signal"):
            graph_item_combo.setCurrentText(
                f"{slot.get('graph_message_name')}.{slot.get('graph_signal')}"
            )

        return group

    def _toggle_multi_auto_width(self, checked: bool):
        self.multi_auto_width_enabled = checked
        if checked:
            self._apply_multi_auto_width()
        else:
            for slot in self.multi_slots:
                group = slot.get("_ui", {}).get("group")
                if group is not None:
                    group.setMinimumWidth(360)
                    group.setMaximumWidth(16777215)

    def _apply_multi_auto_width(self):
        if not getattr(self, "multi_cards_scroll", None):
            return
        if not getattr(self, "multi_cards_layout", None):
            return

        slot_count = len(self.multi_slots)
        if slot_count <= 0:
            return

        viewport_width = self.multi_cards_scroll.viewport().width()
        left, top, right, bottom = self.multi_cards_layout.getContentsMargins()
        spacing = self.multi_cards_layout.spacing()

        usable = max(0, viewport_width - left - right - (spacing * max(0, slot_count - 1)))
        card_width = int(usable / max(1, slot_count))
        card_width = max(280, card_width)

        for slot in self.multi_slots:
            group = slot.get("_ui", {}).get("group")
            if group is None:
                continue
            group.setMinimumWidth(card_width)
            group.setMaximumWidth(card_width)

    def _multi_tx_message_edit_finished(self, slot_index: int):
        self._multi_validate_tx_message_combo(slot_index)

    def _multi_validate_tx_message_combo(self, slot_index: int):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        slot = self.multi_slots[slot_index]
        ui = slot.get("_ui", {})
        combo = ui.get("tx_message_combo")
        if combo is None:
            return

        text = combo.currentText().strip()
        if text == "":
            self._multi_set_slot_tx_message(slot_index, "")
            return

        if text in self._multi_message_name_set:
            self._multi_set_slot_tx_message(slot_index, text)
            return

        prev = slot.get("tx_message_name")
        combo.blockSignals(True)
        combo.setCurrentText(prev or "")
        combo.blockSignals(False)

    def _multi_set_slot_tx_message(self, slot_index: int, message_name: str):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        slot = self.multi_slots[slot_index]
        name = (message_name or "").strip()
        if name == "":
            slot["tx_message_name"] = None
        elif name in self._multi_message_name_set:
            slot["tx_message_name"] = name
        else:
            return
        slot["tx_pending_values"] = {}
        slot["tx_applied_values"] = {}
        slot["tx_ready"] = False
        self._multi_rebuild_slot_tx_ui(slot_index)

    def _multi_graph_item_edit_finished(self, slot_index: int):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        combo = self.multi_slots[slot_index].get("_ui", {}).get("graph_item_combo")
        if combo is None:
            return

        text = combo.currentText().strip()
        if text == "":
            self._multi_set_slot_graph_item(slot_index, "")
            return
        if text in getattr(self, "_multi_graph_items_set", set()):
            self._multi_set_slot_graph_item(slot_index, text)
            return

        prev_msg = self.multi_slots[slot_index].get("graph_message_name")
        prev_sig = self.multi_slots[slot_index].get("graph_signal")
        combo.blockSignals(True)
        combo.setCurrentText(f"{prev_msg}.{prev_sig}" if prev_msg and prev_sig else "")
        combo.blockSignals(False)

    def _multi_graph_item_text_changed(self, slot_index: int, text: str):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        value = (text or "").strip()
        if value == "":
            self._multi_set_slot_graph_item(slot_index, "")
            return
        if value in getattr(self, "_multi_graph_items_set", set()):
            self._multi_set_slot_graph_item(slot_index, value)

    def _multi_set_slot_graph_item(self, slot_index: int, item: str):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        slot = self.multi_slots[slot_index]
        text = (item or "").strip()
        if text == "":
            slot["graph_message_name"] = None
            slot["graph_signal"] = None
            slot["graph_cmd_id"] = None
            slot["time"].clear()
            slot["values"].clear()
            slot["start"] = None
            return
        if "." not in text:
            return
        msg_name, sig_name = text.split(".", 1)
        if msg_name not in self._multi_message_name_set or self.db_main is None:
            return
        message = self.db_main.get_message_by_name(msg_name)
        if not message or sig_name not in [s.name for s in message.signals]:
            return

        slot["graph_message_name"] = msg_name
        slot["graph_signal"] = sig_name
        slot["graph_cmd_id"] = message.frame_id & 0x3F
        slot["time"].clear()
        slot["values"].clear()
        slot["start"] = None

    def _multi_rebuild_slot_tx_ui(self, slot_index: int):
        slot = self.multi_slots[slot_index]
        ui = slot.get("_ui", {})
        signals_form = ui.get("signals_form")
        if signals_form is None:
            return

        while signals_form.rowCount():
            signals_form.removeRow(0)
        ui["signal_fields"] = {}

        name = slot.get("tx_message_name")
        if self.db_main is None or not name:
            return

        message = self.db_main.get_message_by_name(name)
        if not message:
            return

        pending = slot.get("tx_pending_values", {})
        applied = slot.get("tx_applied_values", {})
        for sig in message.signals:
            if sig.name not in pending:
                pending[sig.name] = applied.get(sig.name, 0)
            field = QLineEdit(str(pending.get(sig.name, 0)))
            signals_form.addRow(sig.name, field)
            ui["signal_fields"][sig.name] = field

    def _multi_apply_slot_tx(self, slot_index: int):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        slot = self.multi_slots[slot_index]
        ui = slot.get("_ui", {})
        fields = ui.get("signal_fields", {})
        if not fields:
            return

        new_values = {}
        for name, field in fields.items():
            text = field.text().strip()
            if text == "":
                continue
            try:
                new_values[name] = float(text) if "." in text else int(text)
            except ValueError:
                logic.show_message(self, "Error", f"Invalid value: {name} = '{text}'")
                return

        slot["tx_applied_values"] = {**slot.get("tx_applied_values", {}), **new_values}
        slot["tx_pending_values"] = {**slot.get("tx_pending_values", {}), **new_values}
        slot["tx_ready"] = True

    def add_multi_slot(self):
        if len(self.multi_slots) >= 8:
            return

        slot = {
            "enabled": True,
            "id": 1,
            "tx_message_name": None,
            "tx_pending_values": {},
            "tx_applied_values": {},
            "tx_ready": False,
            "graph_message_name": None,
            "graph_signal": None,
            "graph_cmd_id": None,
            "time": deque(maxlen=500),
            "values": deque(maxlen=500),
            "start": None,
        }
        self.multi_slots.append(slot)
        self._rebuild_multi_cards()

    def _multi_set_slot_enabled(self, slot_index: int, enabled: bool):
        if 0 <= slot_index < len(self.multi_slots):
            self.multi_slots[slot_index]["enabled"] = enabled

    def _multi_set_slot_id(self, slot_index: int, value: int):
        if 0 <= slot_index < len(self.multi_slots):
            self.multi_slots[slot_index]["id"] = value

    def _multi_set_graph_signal(self, slot_index: int, text: str):
        self._multi_set_slot_graph_item(slot_index, text)

    def _multi_edit_slot(self, slot_index: int):
        return

    def _multi_delete_slot(self, slot_index: int):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        self.multi_slots.pop(slot_index)
        self._rebuild_multi_cards()

    def _multi_common_message_edit_finished(self):
        combo = getattr(self, "multi_common_message_combo", None)
        if combo is None:
            return
        text = combo.currentText().strip()
        if text == "":
            self._multi_common_set_message("")
            return
        if text in self._multi_message_name_set:
            self._multi_common_set_message(text)
            return
        combo.blockSignals(True)
        combo.setCurrentText("")
        combo.blockSignals(False)

    def _multi_common_set_message(self, message_name: str):
        name = (message_name or "").strip()

        while self.multi_common_signals_form.rowCount():
            row = self.multi_common_signals_form.takeRow(0)
            if row is None:
                continue
            for item in (row.labelItem, row.fieldItem):
                if item is None:
                    continue
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
        self._multi_common_signal_fields = {}

        if self.db_main is None or not name:
            self.multi_common_message_name = None
            return
        if name not in self._multi_message_name_set:
            return

        self.multi_common_message_name = name
        message = self.db_main.get_message_by_name(name)
        if not message:
            return

        for sig in message.signals:
            value = self._multi_common_values.get(sig.name, 0)
            field = QLineEdit(str(value), self.multi_common_signals_container)
            self.multi_common_signals_form.addRow(sig.name, field)
            self._multi_common_signal_fields[sig.name] = field

    def _multi_common_send(self):
        if self.bus is None or self.db_main is None:
            return
        message_name = getattr(self, "multi_common_message_name", None)
        if not message_name:
            return

        values = {}
        for name, field in getattr(self, "_multi_common_signal_fields", {}).items():
            text = field.text().strip()
            if text == "":
                continue
            try:
                values[name] = float(text) if "." in text else int(text)
            except ValueError:
                logic.show_message(self, "Error", f"Invalid value: {name} = '{text}'")
                return

        target_ids = sorted(
            {int(s.get("id", 0)) & 0x1F for s in self.multi_slots if s.get("enabled", False)}
        )
        if not target_ids:
            return

        logic.send_common_message_to_ids(self, message_name, values, target_ids)

    def _collect_common_signal_values(self) -> dict:
        values = {}
        for name, field in getattr(self, "_multi_common_signal_fields", {}).items():
            text = field.text().strip()
            if text == "":
                continue
            values[name] = float(text) if "." in text else int(text)
        return values

    def serialize_multi_template(self) -> dict:
        common_message = getattr(self, "multi_common_message_name", None)
        common_values = {}
        if common_message:
            try:
                common_values = self._collect_common_signal_values()
            except Exception:
                common_values = {}

        slots = []
        for slot in self.multi_slots:
            graph_item = None
            if slot.get("graph_message_name") and slot.get("graph_signal"):
                graph_item = f"{slot.get('graph_message_name')}.{slot.get('graph_signal')}"

            slots.append(
                {
                    "enabled": bool(slot.get("enabled", True)),
                    "id": int(slot.get("id", 1)),
                    "tx_message_name": slot.get("tx_message_name"),
                    "tx_applied_values": dict(slot.get("tx_applied_values") or {}),
                    "graph_item": graph_item,
                }
            )

        return {
            "version": 1,
            "period_ms": int(self.multi_period_ms.value()),
            "common": {
                "message_name": common_message,
                "signal_values": common_values,
            },
            "slots": slots,
        }

    def apply_multi_template(self, template: dict):
        if not isinstance(template, dict):
            raise ValueError("Invalid template format")

        period_ms = template.get("period_ms", 10)
        self.multi_period_ms.setValue(int(period_ms))

        common = template.get("common") or {}
        self._multi_common_values = dict(common.get("signal_values") or {})
        common_message = common.get("message_name")
        if hasattr(self, "multi_common_message_combo"):
            self.multi_common_message_combo.setCurrentText(common_message or "")
        if common_message and self.db_main is not None:
            self._multi_common_set_message(common_message)
        else:
            self.multi_common_message_name = common_message or None

        slots = []
        for raw in template.get("slots") or []:
            graph_item = raw.get("graph_item") or ""
            graph_message_name = None
            graph_signal = None
            if isinstance(graph_item, str) and "." in graph_item:
                graph_message_name, graph_signal = graph_item.split(".", 1)

            slots.append(
                {
                    "enabled": bool(raw.get("enabled", True)),
                    "id": int(raw.get("id", 1)),
                    "tx_message_name": raw.get("tx_message_name"),
                    "tx_pending_values": {},
                    "tx_applied_values": dict(raw.get("tx_applied_values") or {}),
                    "tx_ready": False,
                    "graph_message_name": graph_message_name,
                    "graph_signal": graph_signal,
                    "graph_cmd_id": None,
                    "time": deque(maxlen=500),
                    "values": deque(maxlen=500),
                    "start": None,
                }
            )

        self.multi_slots = slots[:8]
        self._rebuild_multi_cards()

        if self.db_main is not None:
            for i, slot in enumerate(self.multi_slots):
                if slot.get("graph_message_name") and slot.get("graph_signal"):
                    self._multi_set_slot_graph_item(
                        i, f"{slot['graph_message_name']}.{slot['graph_signal']}"
                    )

    def save_multi_template(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Multi Template",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if not path:
            return

        try:
            payload = self.serialize_multi_template()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logic.show_message(self, "Error", f"Failed to save template.\nError: {e}")

    def load_multi_template(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load Multi Template",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if not path:
            return

        try:
            with open(path, "r", encoding="utf-8") as f:
                template = json.load(f)
            self.apply_multi_template(template)
        except Exception as e:
            logic.show_message(self, "Error", f"Failed to load template.\nError: {e}")

    def refresh_multi_message_list(self):
        self._multi_message_names = []
        self._multi_message_name_set = set()
        if self.db_main is not None:
            self._multi_message_names = [m.name for m in self.db_main.messages]
            self._multi_message_name_set = set(self._multi_message_names)

        graph_items = []
        if self.db_main is not None:
            for msg in self.db_main.messages:
                for sig in msg.signals:
                    graph_items.append(f"{msg.name}.{sig.name}")
        self._multi_graph_items = graph_items
        self._multi_graph_items_set = set(graph_items)

        for slot_index, slot in enumerate(self.multi_slots):
            ui = slot.get("_ui", {})
            tx_combo = ui.get("tx_message_combo")
            graph_combo = ui.get("graph_item_combo")
            if tx_combo is None or graph_combo is None:
                continue

            for combo, current, items in [
                (tx_combo, slot.get("tx_message_name") or "", self._multi_message_names),
                (
                    graph_combo,
                    (
                        f"{slot.get('graph_message_name')}.{slot.get('graph_signal')}"
                        if slot.get("graph_message_name") and slot.get("graph_signal")
                        else ""
                    ),
                    self._multi_graph_items,
                ),
            ]:
                combo.blockSignals(True)
                combo.clear()
                combo.addItem("")
                combo.addItems(items)
                combo.setEnabled(bool(items))

                completer = QCompleter(items, combo)
                completer.setCaseSensitivity(Qt.CaseInsensitive)
                completer.setFilterMode(Qt.MatchContains)
                combo.setCompleter(completer)

                if current and current in set(items):
                    combo.setCurrentText(current)
                else:
                    combo.setCurrentIndex(0)
                combo.blockSignals(False)

            if slot.get("tx_message_name"):
                self._multi_rebuild_slot_tx_ui(slot_index)

        if hasattr(self, "multi_common_message_combo"):
            self.multi_common_message_combo.blockSignals(True)
            self.multi_common_message_combo.clear()
            self.multi_common_message_combo.addItem("")
            self.multi_common_message_combo.addItems(self._multi_message_names)
            self.multi_common_message_combo.setEnabled(bool(self._multi_message_names))
            completer = QCompleter(self._multi_message_names, self.multi_common_message_combo)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains)
            self.multi_common_message_combo.setCompleter(completer)
            self.multi_common_message_combo.blockSignals(False)

    def _on_multi_message_chosen(self, item: QListWidgetItem):
        if self._multi_active_slot_index is None:
            return
        if not (0 <= self._multi_active_slot_index < len(self.multi_slots)):
            return

        name = item.data(Qt.UserRole)
        slot = self.multi_slots[self._multi_active_slot_index]
        slot["message_name"] = name

        ui = slot["_ui"]
        ui["msg_label"].setText(f"Message: {name}")
        ui["sig_combo"].blockSignals(True)
        ui["sig_combo"].clear()
        message = self.db_main.get_message_by_name(name)
        if message:
            for sig in message.signals:
                ui["sig_combo"].addItem(sig.name)
            if ui["sig_combo"].count() > 0:
                ui["sig_combo"].setCurrentIndex(0)
                slot["graph_signal"] = ui["sig_combo"].currentText()
        ui["sig_combo"].blockSignals(False)

        self._populate_multi_editor_for_slot(self._multi_active_slot_index)
        self.multi_stack.setCurrentWidget(self.multi_editor)

    def _populate_multi_editor_for_slot(self, slot_index: int):
        slot = self.multi_slots[slot_index]
        name = slot.get("message_name")
        self.multi_editor_title.setText(name or "Message")

        while self.multi_editor_form_layout.rowCount():
            self.multi_editor_form_layout.removeRow(0)

        if self.db_main is None or not name:
            return

        message = self.db_main.get_message_by_name(name)
        if not message:
            return

        values = slot["signal_values"]
        for sig in message.signals:
            values.setdefault(sig.name, 0)

            field = QLineEdit()
            field.setText(str(values[sig.name]))
            field.textChanged.connect(
                lambda text, s=sig.name, i=slot_index: self._multi_set_signal_text(
                    i, s, text
                )
            )
            self.multi_editor_form_layout.addRow(sig.name, field)

    def _multi_set_signal_text(self, slot_index: int, signal_name: str, text: str):
        if not (0 <= slot_index < len(self.multi_slots)):
            return
        slot = self.multi_slots[slot_index]
        try:
            if "." in text:
                slot["signal_values"][signal_name] = float(text)
            else:
                slot["signal_values"][signal_name] = int(text)
        except ValueError:
            pass

    def refresh_multi_graphs(self):
        if not self.multi_graph_active:
            return
        for slot in self.multi_slots:
            ui = slot.get("_ui")
            if not ui:
                continue
            ui["curve"].setData(list(slot["time"]), list(slot["values"]))

    def multi_graph_on_rx(self, can_id: int, decoded_data: dict):
        node_id = (int(can_id) >> 6) & 0x1F
        cmd_id = int(can_id) & 0x3F
        for slot in self.multi_slots:
            if int(slot.get("id", 0)) != int(node_id):
                continue
            if slot.get("graph_cmd_id") is None:
                continue
            if int(slot.get("graph_cmd_id")) != int(cmd_id):
                continue

            signal_name = slot.get("graph_signal")
            if not signal_name or signal_name not in decoded_data:
                continue

            now = time.monotonic()
            if slot["start"] is None:
                slot["start"] = now
            t = now - slot["start"]
            slot["time"].append(t)
            slot["values"].append(decoded_data[signal_name])

            if self.multi_graph_active:
                ui = slot.get("_ui")
                if ui:
                    ui["curve"].setData(list(slot["time"]), list(slot["values"]))

    def setup_main_panel(self, layout):
        splitter = QSplitter(Qt.Horizontal)

        # 좌측: 메시지 리스트
        self.message_list = QListWidget()
        self.message_list.itemClicked.connect(
            lambda item: logic.select_message(self, item)
        )
        splitter.addWidget(self.message_list)

        # 중앙: 데이터 표시 (스크롤 영역 포함)
        self.data_group = QGroupBox("Message Data")
        self.data_layout = QGridLayout()
        self.data_group.setLayout(self.data_layout)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setWidget(self.data_group)

        center_widget = QWidget()
        center_layout = QVBoxLayout()
        center_layout.addWidget(self.scroll_area)

        self.update_button = QPushButton("Update Message")
        self.update_button.clicked.connect(lambda: logic.update_message(self))
        center_layout.addWidget(self.update_button)

        center_widget.setLayout(center_layout)
        splitter.addWidget(center_widget)

        # 우측: 그래프 및 제어 패널
        right_widget = QWidget()
        graph_layout = QVBoxLayout()

        self.graph_widget = pg.PlotWidget(viewBox=ZoomableViewBox())
        graph_layout.addWidget(self.graph_widget)

        # ✅ 오른쪽 Y축 추가 (ViewBox + AxisItem)
        self.right_axis = pg.AxisItem("right")
        self.right_axis.setLabel(text="Right Y Axis")
        self.graph_widget.plotItem.layout.addItem(self.right_axis, 2, 2)  # row=2, col=2

        self.right_viewbox = pg.ViewBox()
        self.graph_widget.plotItem.scene().addItem(self.right_viewbox)

        # 오른쪽 Y축과 ViewBox 연결
        self.right_axis.linkToView(self.right_viewbox)
        self.right_viewbox.setXLink(
            self.graph_widget.plotItem
        )  # X축은 좌측과 동일하게 연동

        # 그래프 리사이즈 시 오른쪽 ViewBox 자동 정렬
        def update_right_view():
            self.right_viewbox.setGeometry(
                self.graph_widget.plotItem.vb.sceneBoundingRect()
            )

        self.graph_widget.plotItem.vb.sigResized.connect(update_right_view)

        self.graph_widget.setBackground("w")
        self.graph_widget.setLabel("left", "Value")
        self.graph_widget.setLabel("bottom", "Time", units="s")
        self.graph_widget.addLegend()
        self.graph_widget.enableAutoRange(axis="y")
        self.graph_widget.setMouseEnabled(x=True, y=True)
        self.graph_widget.scene().sigMouseMoved.connect(self.mouseMoved)
        self.graph_widget.scene().sigMouseClicked.connect(self.mouseReleaseEvent)

        self.clear_graph_button = QPushButton("Clear Graph")
        self.clear_graph_button.clicked.connect(lambda: logic.clear_graph(self))
        graph_layout.addWidget(self.clear_graph_button)

        self.auto_scale_button = QPushButton("Auto Scale")
        self.auto_scale_button.setCheckable(True)
        self.auto_scale_button.setChecked(True)
        self.auto_scale_button.clicked.connect(lambda: logic.toggle_auto_scale(self))
        graph_layout.addWidget(self.auto_scale_button)

        self.toggle_time_axis_button = QPushButton("Pause Time Axis")
        self.toggle_time_axis_button.setCheckable(True)
        self.toggle_time_axis_button.clicked.connect(
            lambda: logic.toggle_time_axis(self)
        )
        graph_layout.addWidget(self.toggle_time_axis_button)

        self.graph_data_combo = QComboBox()
        graph_layout.addWidget(self.graph_data_combo)
        self.graph_data_combo2 = QComboBox()
        graph_layout.addWidget(self.graph_data_combo2)

        self.pos_checkbox = QCheckBox("Position Control")
        self.vel_checkbox = QCheckBox("Velocity Control")
        self.torq_checkbox = QCheckBox("Torque Control")

        checkbox_layout = QHBoxLayout()
        checkbox_layout.addWidget(self.pos_checkbox)
        checkbox_layout.addWidget(self.vel_checkbox)
        checkbox_layout.addWidget(self.torq_checkbox)
        graph_layout.addLayout(checkbox_layout)

        self.id_input = QLineEdit()
        self.id_input.setPlaceholderText("Enter ID (1-31)")
        graph_layout.addWidget(self.id_input)

        self.scan_button = QPushButton("Scan CAN Bus")
        self.scan_button.clicked.connect(self._on_scan_can_bus_clicked)
        graph_layout.addWidget(self.scan_button)

        self.load_dbc_button = QPushButton("Load DBC File")
        self.load_dbc_button.clicked.connect(lambda: logic.load_dbc_file(self))
        graph_layout.addWidget(self.load_dbc_button)

        self.bootstrap_update_button = QPushButton("BootStrap Update")
        self.bootstrap_update_button.clicked.connect(self.start_bootstrap_update)
        graph_layout.addWidget(self.bootstrap_update_button)

        self.normal_fw_update_button = QPushButton("Normal FW Update")
        self.normal_fw_update_button.clicked.connect(self.start_normalboot_update)
        graph_layout.addWidget(self.normal_fw_update_button)

        self.debug_checkbox = QCheckBox("Enable Debug Output")
        self.debug_checkbox.stateChanged.connect(
            lambda state: logic.toggle_debug_output(self, state)
        )
        graph_layout.addWidget(self.debug_checkbox)

        right_widget.setLayout(graph_layout)
        splitter.addWidget(right_widget)

        # 초기 크기 비율 설정 (선택사항)
        splitter.setSizes([200, 300, 500])

        layout.addWidget(splitter)

        # 제어 체크박스 연결
        self.pos_checkbox.stateChanged.connect(lambda: logic.control_mode_changed(self))
        self.vel_checkbox.stateChanged.connect(lambda: logic.control_mode_changed(self))
        self.torq_checkbox.stateChanged.connect(
            lambda: logic.control_mode_changed(self)
        )

        # Make control mode checkboxes mutually exclusive (only one can be checked).
        self.pos_checkbox.toggled.connect(
            lambda checked: self._set_control_mode_exclusive(self.pos_checkbox, checked)
        )
        self.vel_checkbox.toggled.connect(
            lambda checked: self._set_control_mode_exclusive(self.vel_checkbox, checked)
        )
        self.torq_checkbox.toggled.connect(
            lambda checked: self._set_control_mode_exclusive(self.torq_checkbox, checked)
        )

    def start_bootstrap_update(self):
        if logic.mstg_tx_blocked(self):
            return
        hex_file_path, _ = QFileDialog.getOpenFileName(
            self, "Open Hex File", "", "Hex Files (*.hex)"
        )
        if hex_file_path:
            self.pause_can_updates = True
            self.state_machine = StateMachine(self, hex_file_path)
            self.create_progress_dialog()
            self.state_machine.start_bootstrap()
            self.statemachine_timer.start(10)

    def start_normalboot_update(self):
        if logic.mstg_tx_blocked(self):
            return
        hex_file_path, _ = QFileDialog.getOpenFileName(
            self, "Open Hex File", "", "Hex Files (*.hex)"
        )
        if hex_file_path:
            self.pause_can_updates = True
            self.state_machine = StateMachine(self, hex_file_path)
            self.create_progress_dialog()
            self.state_machine.start_normalboot()
            self.statemachine_timer.start(10)

    def run_next_state(self):
        if self.state_machine:
            self.state_machine.run_next_state()

    def handle_received_message(self, msg):
        logic.handle_received_message(self, msg)

    # Called back from main_window_logic.select_message.
    def update_data_display(self):
        logic.update_data_display(self)

    def update_graph_data_combo(self):
        logic.update_graph_data_combo(self)

    def update_graph(self):
        logic.update_graph(self)

    def _on_scan_can_bus_clicked(self):
        if getattr(self, "active_tab", "single") == "bcu":
            logic.scan_can_bus_bcu(self)
        else:
            logic.scan_can_bus(self)

    def create_progress_dialog(self):
        self.progress_dialog = QProgressDialog(
            "Uploading Bootloader...", "Cancel", 0, 100, self
        )
        self.progress_dialog.setWindowModality(Qt.WindowModal)
        self.progress_dialog.setWindowTitle("Bootloader Update Progress")
        self.progress_dialog.setAutoClose(False)
        self.progress_dialog.setAutoReset(False)
        self.progress_dialog.canceled.connect(self.cancel_update)
        self.progress_dialog.show()

        self.progress_thread = ProgressThread(self.state_machine.total_lines)
        self.progress_thread.progress_updated.connect(self.update_progress_window)
        self.progress_thread.start()
        self.update_in_progress = True

    def update_progress_window(self, value):
        if self.progress_dialog:
            self.progress_dialog.setValue(value)
            if value >= 100:
                self.finish_update()

    def finish_update(self):
        if self.update_in_progress:
            self.update_in_progress = False
            if self.progress_dialog:
                self.progress_dialog.close()
            if self.progress_thread:
                self.progress_thread.stop()
            QMessageBox.information(self, "BootStrap Update", "Update Complete")
        self.pause_can_updates = False

    def statemachine_completed(self):
        self.statemachine_timer.stop()
        if self.state_machine:
            self.state_machine.stop()
        self.state_machine = None
        self.finish_update()

    def cancel_update(self):
        if self.update_in_progress:
            self.update_in_progress = False
            if self.state_machine:
                self.state_machine.stop()
            self.statemachine_timer.stop()
            self.state_machine = None
            if self.progress_dialog:
                self.progress_dialog.close()
            if self.progress_thread:
                self.progress_thread.stop()
            QMessageBox.information(self, "BootStrap Update", "Update Canceled")
        self.pause_can_updates = False

    # def wheelEvent(self, event):
    #     if hasattr(event, "angleDelta"):
    #         pos = event.pos()
    #         if self.graph_widget.geometry().contains(
    #             self.graph_widget.mapFromScene(pos)
    #         ):
    #             zoom_factor = 1.25 if event.angleDelta().y() > 0 else 1 / 1.25
    #             center = self.graph_widget.mapToView(pos)
    #             if self.auto_scale_button.isChecked():
    #                 self.graph_widget.getViewBox().scaleBy((1, zoom_factor), center)
    #             else:
    #                 self.graph_widget.getViewBox().scaleBy(
    #                     (zoom_factor, zoom_factor), center
    #                 )
    #             event.accept()
    #             return
    #     super().wheelEvent(event)

    def mousePressEvent(self, evt):
        if (
            self.pause_time_axis
            and not self.auto_scale_button.isChecked()
            and evt.button() == Qt.LeftButton
        ):
            self.mouse_pressed = True
            self.prev_mouse_pos = evt.pos()
            evt.accept()
        else:
            super().mousePressEvent(evt)

    def mouseReleaseEvent(self, evt):
        logic.mouseReleaseEvent(self, evt)

    def mouseMoved(self, evt):
        logic.mouseMoved(self, evt)

    def closeEvent(self, event):
        self.time_axis_timer.stop()
        self.send_timer.stop()
        self.multi_send_timer.stop()
        self.statemachine_timer.stop()
        if self.state_machine:
            self.state_machine.stop()
        if self.progress_dialog:
            self.progress_dialog.close()
        if not self.disconnecting:
            try:
                logic.disconnect_device(self)
            except (can.CanError, OSError):
                pass
        # disconnect_device stops it only on its normal path.
        if self.can_receiver.isRunning():
            self.can_receiver.stop()
        self.canopen_panel.worker.shutdown()
        if self.progress_thread:
            self.progress_thread.stop()
        event.accept()
        super().closeEvent(event)
