import can
import cantools
from PyQt5.QtWidgets import QFileDialog, QMessageBox, QLineEdit, QListWidgetItem
from PyQt5.QtWidgets import (
    QLabel,
    QMainWindow,
    QGraphicsSceneMouseEvent,
    QGraphicsScene,
)
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtGui import QMouseEvent
import re
import time
import os
import pyqtgraph as pg

from can_adapter import build_bus_kwargs, default_channel


def parse_dbc_to_dict(dbc_file):
    db = cantools.database.load_file(dbc_file)
    message_data = {}

    for message in db.messages:
        message_name = message.name

        signals = {}
        for signal in message.signals:
            signal_name = signal.name
            signals[signal_name] = 0

        message_data[f"{message_name}"] = signals

    return message_data


def connect_device(window):
    device_type = window.device_combo.currentData() or window.device_combo.currentText()
    selected_bitrate = int(window.bitrate_combo.currentText())
    stop_mstg_periodic(window)

    try:
        if window.bus is not None:
            disconnect_device(window)

        channel = window.channel_input.text().strip() or default_channel(str(device_type))
        slcan_baudrate = int(window.slcan_baudrate_combo.currentText())
        kwargs = build_bus_kwargs(
            interface=str(device_type),
            channel=channel,
            bitrate=selected_bitrate,
            slcan_baudrate=slcan_baudrate,
        )
        window.bus = can.Bus(**kwargs)
        window._send_error_shown = False
        if not window.can_receiver.isRunning():
            window.can_receiver.start()
        if hasattr(window, "canopen_panel"):
            window.canopen_panel.on_bus_changed()
        show_message(
            window,
            "Connected",
            f"Connected to {device_type} channel {channel} at {selected_bitrate} bps.",
        )
    except (can.CanError, OSError, ValueError) as e:
        window.bus = None  # 연결 실패 시 bus를 None으로 설정
        show_message(
            window,
            "Connection Error",
            f"Failed to connect to {device_type} device.\nError: {e}",
        )


def disconnect_device(window):
    if window.disconnecting:
        return

    stop_mstg_periodic(window)

    window.disconnecting = True
    try:
        # CANopen first: zero speed, disable and NMT STOPPED need the bus and
        # the receive thread still running.
        if hasattr(window, "canopen_panel"):
            window.canopen_panel.shutdown()
        window.can_receiver.stop()
        # Drop the reference first: a failing shutdown must not leave a
        # half-closed bus behind for the senders.
        bus, window.bus = window.bus, None
        if bus is not None:
            bus.shutdown()
    except (can.CanError, OSError) as e:
        show_message(
            window,
            "Disconnection Error",
            f"Failed to disconnect the device.\nError: {e}",
        )
    finally:
        window.disconnecting = False
        if hasattr(window, "canopen_panel"):
            window.canopen_panel.on_bus_changed()


def load_dbc_file(window):
    options = QFileDialog.Options()
    file_name, _ = QFileDialog.getOpenFileName(
        window, "Open DBC File", "", "DBC Files (*.dbc);;All Files (*)", options=options
    )
    if not file_name:
        return

    target = 'bcu' if getattr(window, 'active_tab', 'single') == 'bcu' else 'main'
    try:
        db = cantools.database.load_file(file_name)
        message_data = parse_dbc_to_dict(file_name)
        uses_adjusted_id = detect_dbc_structure_from_db(db)

        if target == 'bcu':
            window.db_bcu = db
            window.db_bcu_filename = os.path.basename(file_name)
            window.message_data_bcu = message_data
            window.uses_adjusted_id_bcu = uses_adjusted_id
        else:
            window.db_main = db
            window.db_main_filename = os.path.basename(file_name)
            window.message_data_main = message_data
            window.uses_adjusted_id_main = uses_adjusted_id

        if hasattr(window, '_set_active_dbc_context'):
            window._set_active_dbc_context(target)
        else:
            window.db = db
            window.db_filename = os.path.basename(file_name)
            window.message_data = message_data
            window.uses_adjusted_id = uses_adjusted_id
            update_message_list(window)
            update_graph_data_combo(window)

        if hasattr(window, 'refresh_multi_message_list'):
            window.refresh_multi_message_list()

        show_message(window, 'DBC File Loaded', f'DBC file {file_name} loaded successfully.')
    except Exception as e:
        if target == 'bcu':
            window.db_bcu = None
        else:
            window.db_main = None
        show_message(window, 'Error', f'Failed to load DBC file.\nError: {e}')

def stop_mstg_periodic(window):
    """Stop every periodic MSTG (DBC) sender: Single/BCU control mode and Multi."""
    for name in ("pos_checkbox", "vel_checkbox", "torq_checkbox"):
        box = getattr(window, name, None)
        if box is not None and box.isChecked():
            box.setChecked(False)
    for name in ("send_timer", "multi_send_timer"):
        timer = getattr(window, name, None)
        if timer is not None:
            timer.stop()
    button = getattr(window, "multi_start_button", None)
    if button is not None and button.isChecked():
        button.setChecked(False)


def _mstg_send_failed(window, exc):
    """A send to the adapter failed (unplugged, buffer full): stop the
    periodic senders instead of raising out of a timer slot, which would
    abort the application.  The dialog is shown once per connection."""
    stop_mstg_periodic(window)
    print(f"[TX] send failed, periodic MSTG sending stopped: {exc!r}")
    if not getattr(window, "_send_error_shown", False):
        window._send_error_shown = True
        show_message(window, "CAN send error",
                     f"Sending failed and periodic sending was stopped.\nError: {exc}")


def bootloader_running(window) -> bool:
    sm = getattr(window, "state_machine", None)
    return bool(sm is not None and sm.is_running and sm.state != "COMPLETE")


def abort_bootloader(window) -> None:
    """Stop a running or stuck firmware update state machine."""
    window.statemachine_timer.stop()
    sm = getattr(window, "state_machine", None)
    if sm is not None:
        sm.stop()
    window.state_machine = None
    window.update_in_progress = False
    window.pause_can_updates = False
    progress = getattr(window, "progress_thread", None)
    if progress is not None:
        progress.stop()


def canopen_owns_bus(window) -> bool:
    """True while the CANopen tab starts or runs SYNC/heartbeat on this bus."""
    panel = getattr(window, "canopen_panel", None)
    if getattr(panel, "comm_starting", False):
        return True
    drive = getattr(panel, "drive", None)
    return bool(drive is not None and drive.communication_started)


def _notify_blocked(window, title, text):
    """Non-modal: a modal box here would keep the CANopen stop buttons
    unreachable until it is closed."""
    box = QMessageBox(QMessageBox.Information, title, text, QMessageBox.Ok, window)
    box.setModal(False)
    box.setAttribute(Qt.WA_DeleteOnClose)
    box.show()


def mstg_tx_blocked(window) -> bool:
    """Refuse MSTG (DBC) and bootloader frames while CANopen owns the bus.

    Their IDs, (id << 6) | msg, overlap NMT 0x000, SYNC 0x080, the PDOs and
    the SDO channel of the CANopen node.  Stops the periodic senders; the
    dialog is shown once per CANopen session, the status bar every time.
    Never used on the CANopen stop paths.
    """
    if not canopen_owns_bus(window):
        window._mstg_blocked_shown = False
        return False
    stop_mstg_periodic(window)
    text = "CANopen communication is running on this bus: Stop Comm in the CANopen tab first."
    status_bar = getattr(window, "statusBar", None)
    if callable(status_bar):
        status_bar().showMessage("MSTG sending blocked. " + text, 5000)
    if not getattr(window, "_mstg_blocked_shown", False):
        window._mstg_blocked_shown = True
        _notify_blocked(window, "MSTG sending blocked", text)
    return True


def show_message(window, title, message):
    msg_box = QMessageBox()
    msg_box.setIcon(QMessageBox.Information)
    msg_box.setWindowTitle(title)
    msg_box.setText(message)
    msg_box.setStandardButtons(QMessageBox.Ok)
    msg_box.exec_()


def scan_can_bus(window):
    if window.bus is None:
        show_message(window, "Error", "CAN bus is not connected.")
        return
    if mstg_tx_blocked(window):
        return

    window.can_receiver.start_scan()

    # Get_MotState 메시지 송신
    for i in range(16):
        try:
            message = window.db.get_message_by_name("ID00_04_CMD_FUNC_EN")
            # message = window.db.get_message_by_name("ID0_04_Func_En")

            # 메시지 초기화 (필요한 모든 신호 설정)
            data_dict = {signal.name: 0 for signal in message.signals}
            data_dict["GET_SRV_STATE"] = 1  # GET_SRV_STATE 신호
            # data_dict["Get_MotState"] = 1  # GET_SRV_STATE 신호 설정

            data = message.encode(data_dict)
            frame_id = (i << 6) | (
                message.frame_id & 0x3F
            )  # 상위 5비트를 입력 ID로 설정
            msg = can.Message(arbitration_id=frame_id, data=data, is_extended_id=False)
            window.bus.send(msg)
            if window.debug_output:
                print(f"GET_SRV_STATE message sent with ID: {hex(frame_id)}")
        except Exception as e:
            print(f"Failed to send GET_SRV_STATE message: {e}")
            return

    # ID 17번에 대해 BRAKE_STATUS 요청 메시지 송신
    try:
        message = window.db.get_message_by_name("ID17_BRAKE_STATUS")
        data_dict = {
            signal.name: 0 for signal in message.signals
        }  # 필요 시 기본값 설정
        data = message.encode(data_dict)
        frame_id = (17 << 6) | (message.frame_id & 0x3F)
        msg = can.Message(arbitration_id=frame_id, data=data, is_extended_id=False)
        window.bus.send(msg)
        if window.debug_output:
            print(f"ID17_BRAKE_STATUS message sent with ID: {hex(frame_id)}")
    except Exception as e:
        print(f"Failed to send ID17_BRAKE_STATUS message: {e}")

    # 1초 동안 응답 대기
    QTimer.singleShot(1000, lambda: finish_scan(window))


def finish_scan(window):
    detected_ids = window.can_receiver.stop_scan()
    detected_ids_str = "\n".join(f"ID: {did}" for did in detected_ids)
    show_message(window, "Detected CAN IDs", detected_ids_str)


def scan_can_bus_bcu(window):
    if window.bus is None:
        show_message(window, "Error", "CAN bus is not connected.")
        return
    if mstg_tx_blocked(window):
        return
    if getattr(window, 'db_bcu', None) is None:
        show_message(window, "Error", "DBC not loaded.")
        return

    try:
        message = window.db_bcu.get_message_by_name("ID17_01_REPORT_EN")
        data_dict = {signal.name: 0 for signal in message.signals}
        data_dict["STATUS"] = 1
        data = message.encode(data_dict)
        frame_id = (17 << 6) | (message.frame_id & 0x3F)
        msg = can.Message(arbitration_id=frame_id, data=data, is_extended_id=False)
    except Exception as e:
        show_message(window, "Error", f"Failed to build ID17_01_REPORT_EN.\nError: {e}")
        return

    window.can_receiver.start_scan()

    try:
        window.bus.send(msg)
        if getattr(window, "debug_output", False):
            print(f"[BCU][SCAN] REPORT_EN STATUS=1 sent: {hex(frame_id)}")
    except Exception as e:
        show_message(window, "Error", f"Failed to send REPORT_EN enable.\nError: {e}")
        return

    QTimer.singleShot(1000, lambda: finish_scan_bcu(window))


def finish_scan_bcu(window):
    detected_ids = window.can_receiver.stop_scan()
    detected_ids_str = "\n".join(f"ID: {did}" for did in detected_ids)
    show_message(window, "Detected CAN IDs", detected_ids_str)

    if window.bus is None or getattr(window, 'db_bcu', None) is None or mstg_tx_blocked(window):
        return

    try:
        message = window.db_bcu.get_message_by_name("ID17_01_REPORT_EN")
        data_dict = {signal.name: 0 for signal in message.signals}
        data_dict["STATUS"] = 0
        data = message.encode(data_dict)
        frame_id = (17 << 6) | (message.frame_id & 0x3F)
        msg = can.Message(arbitration_id=frame_id, data=data, is_extended_id=False)
        window.bus.send(msg)
        if getattr(window, "debug_output", False):
            print(f"[BCU][SCAN] REPORT_EN STATUS=0 sent: {hex(frame_id)}")
    except Exception as e:
        print(f"[BCU][SCAN] Failed to send REPORT_EN disable: {e}")


def update_message(window):
    if window.bus is None:
        show_message(window, "Error", "CAN bus is not connected.")
        return
    user_id = int(window.id_input.text()) & 0x1F
    if window.current_message_name not in window.message_data_dicts[user_id]:
        window.message_data_dicts[user_id][window.current_message_name] = {}

    message_data = window.message_data_dicts[user_id][window.current_message_name]
    for signal_name in window.db.get_message_by_name(
        window.current_message_name
    ).signals:
        object_name = f"{window.current_message_name}.{signal_name.name}"
        field = window.findChild(QLineEdit, object_name)
        if field is not None:
            try:
                value = field.text()
                if "." in value:
                    message_data[signal_name.name] = float(value)
                else:
                    message_data[signal_name.name] = int(value)
            except ValueError:
                print(f"Invalid value for signal {signal_name.name}")

    # 업데이트된 메시지 데이터를 다시 저장
    window.message_data_dicts[user_id][window.current_message_name] = message_data
    send_message(window, window.current_message_name)


def _build_raw_payload(message, message_data):
    """Convert physical signal values to raw values before encoding."""
    raw_payload = {}

    for signal in message.signals:
        if signal.name not in message_data:
            continue

        value = message_data[signal.name]
        # Convert textual choice labels back to their numeric representation.
        if signal.choices and isinstance(value, str):
            reversed_choices = {v: k for k, v in signal.choices.items()}
            value = reversed_choices.get(value, value)

        scale = getattr(signal, "scale", None)
        offset = getattr(signal, "offset", 0)

        try:
            if scale in (None, 0):
                # For zero scale signals, fall back to the initial value (or 0)
                # because any raw value maps to the same physical value.
                if signal.initial is not None:
                    raw_value = signal.initial
                else:
                    raw_value = value if scale is None else 0
            else:
                raw_value = (value - offset) / scale
        except ZeroDivisionError:
            raw_value = signal.initial if signal.initial is not None else 0

        if not signal.is_float and isinstance(raw_value, float):
            raw_value = int(round(raw_value))

        raw_payload[signal.name] = raw_value

    return raw_payload


def send_message(window, message_name):
    if window.bus is None:
        stop_mstg_periodic(window)

        if not hasattr(window, '_bus_error_shown') or not window._bus_error_shown:
            window._bus_error_shown = True
            show_message(window, 'Error', 'CAN bus is not connected.')

        return
    if mstg_tx_blocked(window):
        return False

    user_id = int(window.id_input.text()) & 0x1F
    message = window.db.get_message_by_name(message_name)
    if not message:
        return

    user_messages = window.message_data_dicts[user_id]
    message_data = user_messages.get(message_name)
    if message_data is None:
        message_data = {signal.name: 0 for signal in message.signals}
        user_messages[message_name] = message_data
    else:
        for signal in message.signals:
            message_data.setdefault(signal.name, 0)

    try:
        raw_payload = _build_raw_payload(message, message_data)
        encoded_data = message.encode(raw_payload, scaling=False)
        frame_id = (user_id << 6) | (message.frame_id & 0x3F)
        msg = can.Message(
            arbitration_id=frame_id, data=encoded_data, is_extended_id=False
        )
        window.bus.send(msg)
        if getattr(window, "debug_output", False):
            hex_payload = " ".join(f"{byte:02X}" for byte in msg.data)
            print(
                f"[TX] {message.name} (0x{frame_id:03X}) :: {hex_payload} | raw={raw_payload}"
            )
    except (ValueError, KeyError, cantools.database.errors.EncodeError) as e:
        print(f"Failed to send message: {e}")
    except (can.CanError, OSError) as e:
        _mstg_send_failed(window, e)
        return False
    return True

def control_mode_changed(window):
    if (
        window.pos_checkbox.isChecked()
        or window.vel_checkbox.isChecked()
        or window.torq_checkbox.isChecked()
    ):
        if mstg_tx_blocked(window):
            return  # unchecked again; this slot runs once more and stops the timer
        print("send_timer start")
        window.send_timer.start(10)  # 10ms 간격으로 메시지 전송 시작
    else:
        window.send_timer.stop()  # 메시지 전송 중지
        print("send_timer stop")


def send_messages(window):
    if window.pos_checkbox.isChecked():
        send_messages_containing(window, "CTRL_POS")
    elif window.vel_checkbox.isChecked():
        send_messages_containing(window, "CTRL_VEL")
    elif window.torq_checkbox.isChecked():
        send_messages_containing(window, "CTRL_TORQ")


def send_messages_containing(window, keyword):
    if hasattr(window, "db_filename") and "common" in window.db_filename.lower():
        # DBC 이름에 common 포함 → 전체 메시지
        for message_name in list(window.message_data.keys()):
            if keyword in message_name:
                if send_message(window, message_name) is False:
                    return
    else:
        # ID 기반 필터링
        user_id = int(window.id_input.text()) & 0x1F
        for message_name in list(window.message_data.keys()):
            if keyword in message_name and f"ID{user_id:02d}_" in message_name:
                if send_message(window, message_name) is False:
                    return


def send_multi_messages(window):
    db = getattr(window, 'db_main', None)
    if window.bus is None or db is None or mstg_tx_blocked(window):
        return
    if not hasattr(window, 'multi_slots'):
        return

    # Send common message periodically when configured.
    common_name = getattr(window, "multi_common_message_name", None)
    if common_name:
        try:
            if hasattr(window, "_collect_common_signal_values"):
                common_values = window._collect_common_signal_values()
            else:
                common_values = dict(getattr(window, "_multi_common_values", {}) or {})
        except ValueError:
            common_values = {}

        target_ids = sorted(
            {int(s.get("id", 0)) & 0x1F for s in window.multi_slots if s.get("enabled", False)}
        )
        if target_ids:
            send_common_message_to_ids(window, common_name, common_values, target_ids)

    for slot in window.multi_slots:
        if not slot.get('enabled', False):
            continue
        if not slot.get('tx_ready', False):
            continue

        message_name = slot.get('tx_message_name')
        if not message_name:
            continue

        slot_id = int(slot.get('id', 0)) & 0x1F
        message = db.get_message_by_name(message_name)
        if not message:
            continue

        message_data = {sig.name: 0 for sig in message.signals}
        message_data.update(slot.get('tx_applied_values') or {})
        try:
            raw_payload = _build_raw_payload(message, message_data)
            encoded_data = message.encode(raw_payload, scaling=False)
            frame_id = (slot_id << 6) | (message.frame_id & 0x3F)
            msg = can.Message(arbitration_id=frame_id, data=encoded_data, is_extended_id=False)
            window.bus.send(msg)
            if getattr(window, 'debug_output', False):
                hex_payload = ' '.join(f'{byte:02X}' for byte in msg.data)
                print(f'[TX][MULTI] id={slot_id} {message.name} (0x{frame_id:03X}) :: {hex_payload} | raw={raw_payload}')
        except (ValueError, KeyError, cantools.database.errors.EncodeError) as e:
            if getattr(window, 'debug_output', False):
                print(f'[TX][MULTI] Failed to send {message_name}: {e}')
        except (can.CanError, OSError) as e:
            _mstg_send_failed(window, e)
            return

def send_common_message_to_ids(window, message_name: str, signal_values: dict, target_ids):
    db = getattr(window, 'db_main', None)
    if window.bus is None or db is None or mstg_tx_blocked(window):
        return
    if not message_name:
        return

    message = db.get_message_by_name(message_name)
    if not message:
        return

    message_data = {sig.name: 0 for sig in message.signals}
    message_data.update(signal_values or {})

    try:
        raw_payload = _build_raw_payload(message, message_data)
        encoded_data = message.encode(raw_payload, scaling=False)
    except (ValueError, KeyError, cantools.database.errors.EncodeError) as e:
        if getattr(window, 'debug_output', False):
            print(f'[TX][COMMON] Failed to encode {message_name}: {e}')
        return

    for target_id in target_ids:
        slot_id = int(target_id) & 0x1F
        frame_id = (slot_id << 6) | (message.frame_id & 0x3F)
        msg = can.Message(arbitration_id=frame_id, data=encoded_data, is_extended_id=False)
        try:
            window.bus.send(msg)
            if getattr(window, 'debug_output', False):
                hex_payload = ' '.join(f'{byte:02X}' for byte in msg.data)
                print(f'[TX][COMMON] id={slot_id} {message.name} (0x{frame_id:03X}) :: {hex_payload} | raw={raw_payload}')
        except (can.CanError, OSError) as e:
            _mstg_send_failed(window, e)
            return
        except Exception as e:
            if getattr(window, 'debug_output', False):
                print(f'[TX][COMMON] Failed to send id={slot_id} {message_name}: {e}')

def update_data_display(window):
    user_id = int(window.id_input.text()) & 0x1F
    if window.current_message_name in window.message_data_dicts[user_id]:
        message_data = window.message_data_dicts[user_id][window.current_message_name]
    else:
        message_data = {}

    # 기존 위젯 제거
    while window.data_layout.count():
        child = window.data_layout.takeAt(0)
        if child.widget():
            child.widget().deleteLater()

    # 위젯 생성
    if window.db and window.current_message_name:  # DBC 파일이 로드된 경우
        message = window.db.get_message_by_name(window.current_message_name)
        for i, signal in enumerate(message.signals):
            label = QLabel(signal.name)
            value = QLineEdit(str(message_data.get(signal.name, 0)))
            object_name = f"{window.current_message_name}.{signal.name}"
            value.setObjectName(object_name)
            window.data_layout.addWidget(label, i, 0)
            window.data_layout.addWidget(value, i, 1)


def update_data_fields(window, message_name, decoded_data):
    for signal_name, signal_value in decoded_data.items():
        object_name = f"{message_name}.{signal_name}"
        field = window.findChild(QLineEdit, object_name)
        if field is not None:
            field.setText(str(signal_value))


def update_message_list(window):
    window.message_list.clear()

    def extract_sort_key(name):
        # ex) ID00_01_CTRL_POS → (0, 1, 'CTRL_POS')
        match = re.match(r"ID(\d+)_([^_]+)(?:_(.*))?", name)
        if match:
            id_num = int(match.group(1))
            sub_num = match.group(2)
            try:
                sub_val = int(sub_num)
            except ValueError:
                sub_val = float("inf")
            rest = match.group(3) or ""
            return (0, id_num, sub_val, rest)
        else:
            return (1, name)  # ID가 없는 건 뒤쪽에 알파벳 순

    sorted_names = sorted(window.message_data.keys(), key=extract_sort_key)

    for name in sorted_names:
        window.message_list.addItem(QListWidgetItem(name))


def update_graph_data_combo(window):
    window.graph_data_combo.clear()
    window.graph_data_combo2.clear()

    # ✅ None 항목 먼저 삽입
    window.graph_data_combo.addItem("None")
    window.graph_data_combo2.addItem("None")

    items = []

    for message_name, signals in window.message_data.items():
        for signal_name in signals.keys():
            items.append(f"{message_name}.{signal_name}")

    def sort_key(item):
        # item 예: ID00_04_CTRL_POS.ANGLE
        match = re.match(r"ID(\d+)_([0-9]+)?_?([^.]*)\.(.*)", item)
        if match:
            id_num = int(match.group(1))
            sub_id = int(match.group(2)) if match.group(2) else 9999
            mid_name = match.group(3)
            signal = match.group(4)
            return (id_num, sub_id, mid_name, signal)
        return (float("inf"), item)

    items.sort(key=sort_key)

    for item in items:
        window.graph_data_combo.addItem(item)
        window.graph_data_combo2.addItem(item)


def update_graph(window):
    if not getattr(window, "single_graph_active", True):
        return

    selected = window.graph_data_combo.currentText()
    selected2 = window.graph_data_combo2.currentText()

    # 둘 다 비었거나 "None" 선택이면 return
    if (not selected or selected == "None") and (not selected2 or selected2 == "None"):
        return

    now = time.time()
    if window.graph_start_time is None:
        window.graph_start_time = now
    timestamp = now - window.graph_start_time
    time_window = 10.0

    def process_signal(selection, color, use_right_yaxis=False):
        if not selection or selection == "None":
            return

        try:
            msg_name, sig_name = selection.split(".")
            user_id = int(window.id_input.text()) & 0x1F
            value = window.message_data_dicts[user_id][msg_name][sig_name]
            key = f"{msg_name}.{sig_name}"

            if key not in window.graph_data:
                window.graph_data[key] = ([], [])

            x_data, y_data = window.graph_data[key]
            x_data.append(timestamp)
            y_data.append(value)

            while x_data and (timestamp - x_data[0]) > time_window:
                x_data.pop(0)
                y_data.pop(0)

            if key not in window.graph_plot_items:
                if use_right_yaxis:
                    plot_item = pg.PlotCurveItem(pen=color, name=key)
                    window.right_viewbox.addItem(plot_item)
                else:
                    plot_item = window.graph_widget.plot(
                        [], [], pen=color, name=key, symbol=None
                    )
                window.graph_plot_items[key] = plot_item

            plot_item = window.graph_plot_items[key]
            plot_item.setData(x_data, y_data)
            plot_item.show()  # 다시 표시

            if window.debug_output:
                print(
                    f"[GRAPH] key={key}, value={value}, timestamp={timestamp:.2f}, points={len(x_data)}"
                )

        except Exception as e:
            print(f"[GRAPH] Failed to process {selection}: {e}")

    # ✅ 그래프 초기화 또는 숨김 처리
    for key, plot_item in window.graph_plot_items.items():
        plot_item.hide()  # 전부 숨겨놓고, 필요한 것만 다시 표시

    # 선택된 신호만 다시 그리기
    process_signal(selected, "b", use_right_yaxis=False)
    process_signal(selected2, "r", use_right_yaxis=True)

    # x축 고정 범위
    window.graph_widget.setXRange(timestamp - time_window, timestamp)

    # y축 오토스케일
    window.graph_widget.enableAutoRange(axis="y", enable=True)
    window.right_viewbox.enableAutoRange(axis="y", enable=True)


def toggle_time_axis(window):
    window.pause_time_axis = not window.pause_time_axis
    if window.pause_time_axis:
        window.toggle_time_axis_button.setText("Resume Time Axis")
    else:
        window.toggle_time_axis_button.setText("Pause Time Axis")


def clear_graph(window):
    # 데이터, PlotItem 관리 dict 초기화
    window.graph_data.clear()

    # PlotItem 제거
    for key, plot_item in window.graph_plot_items.items():
        try:
            window.graph_widget.removeItem(plot_item)
        except Exception:
            pass
        try:
            window.right_viewbox.removeItem(plot_item)
        except Exception:
            pass
    window.graph_plot_items.clear()

    # 전체 Plot 위젯 정리
    window.graph_widget.clear()
    window.graph_start_time = None

    if window.debug_output:
        print("[GRAPH] Graph cleared and time reset")


def toggle_auto_scale(window):
    if window.auto_scale_button.isChecked():
        window.graph_widget.enableAutoRange(axis="y")
    else:
        window.graph_widget.disableAutoRange(axis="y")


def mouseReleaseEvent(window, evt):
    if isinstance(evt, QMouseEvent):
        if window.pause_time_axis and not window.auto_scale_button.isChecked():
            if (
                hasattr(window, "mouse_pressed")
                and window.mouse_pressed
                and evt.button() == Qt.LeftButton
            ):
                window.mouse_pressed = False
                evt.accept()
            else:
                QMainWindow.mouseReleaseEvent(window, evt)
        else:
            QMainWindow.mouseReleaseEvent(window, evt)
    elif isinstance(evt, QGraphicsSceneMouseEvent):
        if window.pause_time_axis and not window.auto_scale_button.isChecked():
            if (
                hasattr(window, "mouse_pressed")
                and window.mouse_pressed
                and evt.button() == Qt.LeftButton
            ):
                window.mouse_pressed = False
                evt.accept()
            else:
                QGraphicsScene.mouseReleaseEvent(window, evt)
        else:
            QGraphicsScene.mouseReleaseEvent(window, evt)


def mouseMoved(window, evt):
    if (
        window.pause_time_axis
        and not window.auto_scale_button.isChecked()
        and hasattr(window, "mouse_pressed")
        and window.mouse_pressed
    ):
        diff = window.prev_mouse_pos - evt
        window.graph_widget.getViewBox().translateBy(diff.x(), diff.y())
        window.prev_mouse_pos = evt


def handle_received_message(window, msg):

    if getattr(window, 'pause_can_updates', False):
        return

    active_tab = getattr(window, 'active_tab', 'single')
    if active_tab == 'canopen':
        return  # the CANopen tab reads its own frames through canopen_network
    if active_tab == 'bcu':
        db = getattr(window, 'db_bcu', None)
        uses_adjusted_id = bool(getattr(window, 'uses_adjusted_id_bcu', False))
    else:
        db = getattr(window, 'db_main', None)
        uses_adjusted_id = bool(getattr(window, 'uses_adjusted_id_main', False))

    if db is None:
        return

    can_id = msg.arbitration_id
    frame_id = can_id & 0x3F if uses_adjusted_id else can_id

    try:
        message = db.get_message_by_frame_id(frame_id)
    except KeyError:
        return

    try:
        decoded_data = db.decode_message(frame_id, msg.data, decode_choices=False)
    except Exception:
        return

    if active_tab == 'multi':
        if hasattr(window, 'multi_graph_on_rx'):
            window.multi_graph_on_rx(can_id, decoded_data)
        return

    user_id = None
    try:
        user_id = int(window.id_input.text()) & 0x1F
    except Exception:
        user_id = None

    if user_id is None:
        return

    upper_5_bits_id = (can_id >> 6) & 0x1F
    if upper_5_bits_id != user_id:
        return

    full_message_name = message.name
    if full_message_name not in window.message_data_dicts[user_id]:
        window.message_data_dicts[user_id][full_message_name] = {}

    window.message_data_dicts[user_id][full_message_name].update(decoded_data)
    update_data_fields(window, full_message_name, decoded_data)
    update_graph(window)

def select_message(main_window, item):
    main_window.current_message_name = item.text()
    main_window.update_data_display()

    # 현재 선택된 signal 텍스트 백업
    current_signal1 = main_window.graph_data_combo.currentText()
    current_signal2 = main_window.graph_data_combo2.currentText()

    # 콤보 박스 아이템 갱신
    main_window.update_graph_data_combo()

    # 콤보1: 이전 선택 항목 유지 또는 첫 번째로 fallback
    if current_signal1 in [
        main_window.graph_data_combo.itemText(i)
        for i in range(main_window.graph_data_combo.count())
    ]:
        main_window.graph_data_combo.setCurrentText(current_signal1)
    elif main_window.graph_data_combo.count() > 0:
        main_window.graph_data_combo.setCurrentIndex(0)

    # 콤보2: 이전 선택 항목 유지 또는 첫 번째로 fallback
    if current_signal2 in [
        main_window.graph_data_combo2.itemText(i)
        for i in range(main_window.graph_data_combo2.count())
    ]:
        main_window.graph_data_combo2.setCurrentText(current_signal2)
    elif main_window.graph_data_combo2.count() > 0:
        main_window.graph_data_combo2.setCurrentIndex(0)

    # 그래프 갱신
    main_window.update_graph()


def toggle_debug_output(main_window, state):
    main_window.debug_output = state == Qt.Checked


def detect_dbc_structure_from_db(db):
    """Analyze message names to decide adjusted-ID mode (ID00_ only => adjusted)."""
    if db is None:
        return False
    all_message_names = [msg.name for msg in db.messages]
    has_multiple_ids = any(
        name.startswith("ID") and not name.startswith("ID00_") for name in all_message_names
    )
    return not has_multiple_ids


def detect_dbc_structure(window):
    window.uses_adjusted_id = detect_dbc_structure_from_db(getattr(window, 'db', None))
