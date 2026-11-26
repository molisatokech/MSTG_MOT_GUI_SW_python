from PyQt5.QtCore import QThread, pyqtSignal
from queue import Queue, Empty, Full
import threading
import time


# Back-off after a receive error (adapter unplugged, serial port gone):
# without it the loop spins printing the same error.
RX_ERROR_BACKOFF_S = 0.1


class CANReceiver(QThread):
    message_received = pyqtSignal(object)
    # Text of the first error in a run of receive errors (not one per frame).
    receive_error = pyqtSignal(str)

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.running = False
        self.scanning = False
        self.detected_ids = set()
        self.message_queue = Queue(maxsize=0)
        self.queue_lock = threading.Lock()
        # Only the bootloader reads the queue; frames are queued while it
        # runs (set_capture), otherwise the queue would grow without bound.
        self.capture = False

    def set_capture(self, enabled: bool) -> None:
        """Queue frames for get_message() (bootloader); starts empty."""
        if enabled:
            self.flush()
            self.capture = True
        else:
            self.capture = False
            self.flush()

    def run(self):
        print("[CANReceiver] Thread started")
        self.running = True
        failing = False
        while self.running:
            bus = self.main_window.bus
            if bus is None:
                time.sleep(0.1)
                continue
            try:
                # A short blocking wait instead of a 0 s poll: the old loop
                # spun one CPU core at 100 % between frames.
                msg = bus.recv(timeout=0.005)
            except Exception as e:  # any escape would abort the process
                if not failing:
                    failing = True
                    self.log_debug(f"receive error: {e!r}")
                    self.receive_error.emit(repr(e))
                time.sleep(RX_ERROR_BACKOFF_S)
                continue
            failing = False
            if msg is None:
                continue
            try:
                self._dispatch(msg)
            except Exception as e:
                self.log_debug(f"dispatch error: {e!r}")

    def _dispatch(self, msg):
        # CANopen shares this single reader (two readers on one SLCAN port
        # would split the frames between them).
        network = getattr(self.main_window, "canopen_network", None)
        if network is not None and not msg.is_error_frame:
            try:
                network.notify(msg.arbitration_id, msg.data, msg.timestamp)
            except Exception as e:
                self.log_debug(f"CANopen dispatch error: {e}")
        if msg.arbitration_id == 0:
            return
        if self.capture:
            self.add_message(msg)
        if self.scanning:
            self.detected_ids.add((msg.arbitration_id >> 6) & 0x1F)
        # The DBC tabs decode in the GUI thread; the CANopen tab reads its
        # frames through canopen_network, so skip the per-frame signal there.
        if getattr(self.main_window, "active_tab", None) != "canopen":
            self.message_received.emit(msg)

    def add_message(self, msg):
        with self.queue_lock:
            try:
                self.message_queue.put_nowait(msg)
            except Full:
                self.log_debug("Queue is full, message discarded")

    def get_message(self):
        with self.queue_lock:
            if not self.message_queue.empty():
                return self.message_queue.get_nowait()
            return None

    def queue_size(self):
        with self.queue_lock:
            size = self.message_queue.qsize()
            return size

    def flush(self) -> int:
        """Flush only the app-internal RX queue (does not affect the CAN driver)."""
        flushed = 0
        with self.queue_lock:
            while True:
                try:
                    self.message_queue.get_nowait()
                    flushed += 1
                except Empty:
                    break
        return flushed

    def stop(self):
        self.running = False
        self.wait()

    def log_debug(self, message):
        print(f"CANReceiver: {message}")

    def start_scan(self):
        """CAN ID 스캔을 시작합니다."""
        self.scanning = True
        self.detected_ids.clear()

    def stop_scan(self):
        """CAN ID 스캔을 중지하고, 탐지된 ID를 반환합니다."""
        self.scanning = False
        return self.detected_ids
