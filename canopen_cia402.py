"""CANopen CiA 402 (Profile Velocity) master for the MSTG drive, GUI-agnostic.

The sequence is the board-proven one from the firmware repository
(Tools/CANopen/examples/python_canopen_cia402/common.py):

* 1 Mbit/s CAN, device node 1 by default, master heartbeat as node 127
* PRE-OP: SDO disable, mode 3 (profile velocity), target 0, PDO COB-ID check
* SYNC at the device's active 0x1006 period, RPDO1 (controlword, mode,
  target velocity) sent atomically just before each SYNC
* NMT OPERATIONAL only once 0x1001 is clear and confirmed by heartbeat
* teardown: zero speed, SWITCH ON DISABLED, NMT STOPPED confirmed, then the
  periodic producers are withdrawn

Unlike the example client this one does not open its own CAN port.  It is
attached to a python-can bus the GUI already owns; the GUI's single receive
thread feeds every frame to ``network.notify`` (see can_receiver.py), so
there is never a second reader on the SLCAN port.
"""
from __future__ import annotations

import contextlib
import ctypes
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import canopen
from canopen.profiles.p402 import BaseNode402, State402
from canopen.sdo.exceptions import SdoCommunicationError

MASTER_NODE_ID = 127
MASTER_HEARTBEAT_S = 0.100
PROFILE_VELOCITY = 3
VELOCITY_UNITS_PER_RPM = 10.0
NMT_OPERATIONAL = 0x05
NMT_PRE_OPERATIONAL = 0x7F
NMT_STOPPED = 0x04
# Below this |actual velocity| the shaft counts as stopped before disabling.
STANDSTILL_RPM = 20.0
# Longest wait for the ramp to standstill before disabling anyway.
SERVO_OFF_RAMP_TIMEOUT_S = 10.0
STOP_COMM_RAMP_TIMEOUT_S = 5.0
NMT_NAMES = {0x00: "BOOTUP", 0x04: "STOPPED", 0x05: "OPERATIONAL",
             0x7F: "PRE-OPERATIONAL"}


# Objects whose write is an action, not a setting: store/restore parameters,
# the controlword, and the manufacturer area (calibration and service
# commands live there).
_NO_RETRY_WRITE = frozenset({0x1010, 0x1011, 0x6040})


class OperationInterrupted(RuntimeError):
    """A ramp wait was cut short by interrupt(); caught inside the drive,
    which then quick-stops on the spot."""


def write_retry_safe(index: int) -> bool:
    """True when writing ``index`` twice has the same effect as once."""
    return index not in _NO_RETRY_WRITE and not 0x2000 <= index <= 0x5FFF


def statusword_state(value: int) -> str:
    """Decode the CiA 402 state while ignoring legitimate option bits."""
    for state, (mask, expected) in State402.SW_MASK.items():
        if value & mask == expected:
            return state
    return "UNKNOWN"


def heartbeat_config(consumer: int, producer_ms: int, device_node: int):
    """Decode 1016:1/1017.  Returns (master node, master period s, device
    heartbeat timeout s); a zero consumer or producer disables that side."""
    timeout_ms = consumer & 0xFFFF
    master_node = (consumer >> 16) & 0xFF
    if consumer >> 24 or not 0 <= producer_ms <= 65535:
        raise ValueError("invalid heartbeat configuration")
    if timeout_ms == 0 or master_node == 0:
        master = (None, None)
    else:
        if master_node == device_node or not 1 <= master_node <= 127:
            raise ValueError("invalid master heartbeat node")
        # Produce at half the consumer timeout, never slower than 100 ms.
        master = (master_node, min(MASTER_HEARTBEAT_S, timeout_ms / 2000.0))
    device_timeout = (None if producer_ms == 0
                      else max(1.0, producer_ms * 3 / 1000.0))
    return master[0], master[1], device_timeout


class _MacActivity:
    """NSProcessInfo activity that keeps macOS from App-Napping the GUI.

    A Cocoa app whose window is behind another app gets its timers coalesced
    and its threads throttled; the 10 ms SYNC and the master heartbeat then
    stall long enough for the drive's heartbeat consumer to time out (EMCY
    0x8130, drop to PRE-OPERATIONAL).  Pure ctypes, no pyobjc needed.
    """
    # NSActivityUserInitiated | NSActivityLatencyCritical
    OPTIONS = 0x00FFFFFF | 0xFF00000000

    def __init__(self):
        import ctypes.util
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        send = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        msg = lambda *types: ctypes.CFUNCTYPE(*types)(send)  # noqa: E731
        sel, cls = objc.sel_registerName, objc.objc_getClass
        vp = ctypes.c_void_p
        info = msg(vp, vp, vp)(cls(b"NSProcessInfo"), sel(b"processInfo"))
        reason = msg(vp, vp, vp, ctypes.c_char_p)(
            cls(b"NSString"), sel(b"stringWithUTF8String:"), b"CANopen SYNC and heartbeat")
        token = msg(vp, vp, vp, ctypes.c_uint64, vp)(
            info, sel(b"beginActivityWithOptions:reason:"), self.OPTIONS, reason)
        self._token = msg(vp, vp, vp)(token, sel(b"retain"))
        self._end = lambda: msg(None, vp, vp, vp)(info, sel(b"endActivity:"), self._token)
        self._release = lambda: msg(None, vp, vp)(self._token, sel(b"release"))

    def close(self):
        if self._token:
            self._end()
            self._release()
            self._token = None


@contextlib.contextmanager
def high_resolution_timer():
    """Keep the 10 ms SYNC thread on time: 1 ms timer resolution on Windows,
    App Nap / timer-coalescing opt-out on macOS (no-op elsewhere)."""
    if sys.platform == "darwin":
        activity = None
        try:
            activity = _MacActivity()
        except Exception:
            activity = None
        try:
            yield activity is not None
        finally:
            if activity is not None:
                activity.close()
        return
    if not hasattr(ctypes, "WinDLL"):
        yield False
        return
    winmm = ctypes.WinDLL("winmm")
    granted = winmm.timeBeginPeriod(1) == 0
    try:
        yield granted
    finally:
        if granted:
            winmm.timeEndPeriod(1)


# The drive answers each SYNC with a burst of TPDOs (0x181..0x481).  A frame
# from this master with a higher COB-ID that meets that burst loses
# arbitration, and the CANable SLCAN adapter then drops it instead of
# retransmitting (bench 2026-11-23: in OP, 0x7E0 lost 70/3000, 0x0F0 0/3000,
# PRE-OP 0/1500).  SDO requests and the master heartbeat are therefore held
# for the quiet part of the SYNC cycle: after the burst (it reached the Mac
# 0.8-3.6 ms after the SYNC send on the bench), before the RPDO
# that precedes the next SYNC.
QUIET_AFTER_SYNC_S = 0.003
QUIET_BEFORE_RPDO_S = 0.0005


def quiet_wait_s(since_sync_s: float, period_s: float, rpdo_lead_s: float) -> float:
    """Seconds to wait so a send lands in the quiet part of the SYNC cycle.

    ``since_sync_s`` is the time since the last SYNC send started.  Zero when
    already inside the window, or when SYNC has stalled (more than 1.5
    periods): with no cycle there is no burst to avoid.
    """
    if period_s <= 0.0 or since_sync_s < 0.0 or since_sync_s > 1.5 * period_s:
        return 0.0
    opens = min(QUIET_AFTER_SYNC_S, period_s / 3.0)
    closes = period_s - rpdo_lead_s - QUIET_BEFORE_RPDO_S
    if closes <= opens:
        return 0.0
    if since_sync_s < opens:
        return opens - since_sync_s
    if since_sync_s <= closes:
        return 0.0
    return period_s - since_sync_s + opens


def _sdo_request(arbitration_id: int) -> bool:
    return 0x600 <= arbitration_id <= 0x67F


def _heartbeat(arbitration_id: int) -> bool:
    return 0x700 <= arbitration_id <= 0x77F


def hold_for_quiet(bus) -> None:
    """Sleep until the quiet part of the SYNC cycle; no-op without SYNC.

    Call it with no lock held that the SYNC thread needs: python-canopen's
    Network.send_message holds its send_lock around bus.send, so SDO waits
    in front of that call (see Cia402Drive), never inside bus.send.
    """
    cycle = getattr(bus, "_mstg_sync_cycle", None)
    if cycle is None:
        return
    for _ in range(3):
        last = getattr(bus, "_mstg_last_sync_send_started", None)
        if last is None:
            return
        wait = quiet_wait_s(time.perf_counter() - last, *cycle)
        if wait <= 0.0:
            return
        time.sleep(wait)


def serialise_bus_writes(bus) -> None:
    """Serialise bus.send across the GUI, SYNC and heartbeat threads.

    pyserial on Windows has one OVERLAPPED write structure per port; the SYNC
    thread also needs the instant it really owns the port.  While a SYNC
    producer is running (it sets ``_mstg_sync_cycle``), the master heartbeat
    waits here for the quiet part of the cycle: python-can's periodic thread
    sends it straight to bus.send, holding no lock SYNC needs.  SDO requests
    wait one level up, in Cia402Drive.  Idempotent.
    """
    if getattr(bus, "_mstg_send_serialised", False):
        return
    lock = threading.Lock()
    original_send = bus.send

    def locked_send(message, timeout=None):
        if _heartbeat(message.arbitration_id):
            hold_for_quiet(bus)
        with lock:
            if message.arbitration_id == 0x080 and len(message.data) == 0:
                bus._mstg_last_sync_send_started = time.perf_counter()
            return original_send(message, timeout)

    bus.send = locked_send
    bus._mstg_send_serialised = True


def _mac_realtime_thread(period_s: float) -> bool:
    """Mach time-constraint policy for the calling thread (macOS only).

    The drive faults its SYNC consumer after 1.5 periods (15 ms at 10 ms), so
    the SYNC thread must not be parked behind GUI work or timer coalescing.
    """
    if sys.platform != "darwin":
        return False
    try:
        import ctypes.util

        class _Timebase(ctypes.Structure):
            _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

        libc = ctypes.CDLL(ctypes.util.find_library("c"))
        tb = _Timebase()
        libc.mach_timebase_info(ctypes.byref(tb))
        to_abs = lambda seconds: int(seconds * 1e9 * tb.denom / tb.numer)  # noqa: E731
        # period, computation, constraint, preemptible
        policy = (ctypes.c_uint32 * 4)(to_abs(period_s), to_abs(0.001),
                                       to_abs(min(period_s / 2.0, 0.005)), 1)
        libc.mach_thread_self.restype = ctypes.c_uint32
        THREAD_TIME_CONSTRAINT_POLICY = 2
        return libc.thread_policy_set(libc.mach_thread_self(), THREAD_TIME_CONSTRAINT_POLICY,
                                      policy, 4) == 0
    except Exception:
        return False


class NonBunchingSyncProducer:
    """SYNC on a deadline without replaying missed periods (see common.py)."""

    def __init__(self, network: canopen.Network, period_s: float,
                 before_sync: Callable[[], None] | None = None):
        self.network = network
        self.period_s = period_s
        self.before_sync = before_sync
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.sent = 0
        self.min_gap_s: float | None = None
        self.max_gap_s: float | None = None
        self._last_sent: float | None = None
        self.error: str | None = None
        self.realtime = False
        self._switch_interval: float | None = None

    def start(self) -> None:
        if self._thread is None:
            # serialise_bus_writes() reads this to keep SDO requests out of
            # the TPDO burst that answers each SYNC.
            self.network.bus._mstg_sync_cycle = (self.period_s, min(0.003, self.period_s / 2.0))
            # A shorter GIL switch interval lets the SYNC thread take the GIL
            # back from the GUI/receive threads within ~1 ms (default 5 ms).
            self._switch_interval = sys.getswitchinterval()
            sys.setswitchinterval(0.0005)
            self._thread = threading.Thread(target=self._run, name="canopen-sync",
                                            daemon=True)
            self._thread.start()

    def _run(self) -> None:
        self.realtime = _mac_realtime_thread(self.period_s)
        next_sync = time.perf_counter()
        lead_s = min(0.003, self.period_s / 2.0)
        try:
            while not self._stop.is_set():
                remaining = next_sync - lead_s - time.perf_counter()
                if remaining > 0:
                    self._stop.wait(remaining)
                    continue
                if self.before_sync is not None:
                    self.before_sync()
                while not self._stop.is_set():
                    remaining = next_sync - time.perf_counter()
                    if remaining <= 0:
                        break
                    self._stop.wait(remaining)
                if self._stop.is_set():
                    break
                call_started = time.perf_counter()
                self.network.send_message(0x080, b"")
                started = getattr(self.network.bus, "_mstg_last_sync_send_started",
                                  call_started)
                with self._lock:
                    if self._last_sent is not None:
                        gap = started - self._last_sent
                        self.min_gap_s = gap if self.min_gap_s is None else min(self.min_gap_s, gap)
                        self.max_gap_s = gap if self.max_gap_s is None else max(self.max_gap_s, gap)
                    self._last_sent = started
                    self.sent += 1
                next_sync = started + self.period_s
        except Exception as exc:
            with self._lock:
                self.error = repr(exc)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        with contextlib.suppress(AttributeError):
            self.network.bus._mstg_sync_cycle = None
        if self._switch_interval is not None:
            sys.setswitchinterval(self._switch_interval)
            self._switch_interval = None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "sent": self.sent,
                "minGapMs": None if self.min_gap_s is None else round(self.min_gap_s * 1e3, 2),
                "maxGapMs": None if self.max_gap_s is None else round(self.max_gap_s * 1e3, 2),
                "error": self.error,
                "realtime": self.realtime,
            }


class WireMonitor:
    """Heartbeat, EMCY and TPDO observations (thread-safe)."""

    def __init__(self, network: canopen.Network, node: BaseNode402):
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.network = network
        self.heartbeat_state: int | None = None
        self.last_heartbeat_s: float | None = None
        self.statusword: int | None = None
        self.mode_display: int | None = None
        self.velocity_units: int | None = None
        self.velocity_sample_count = 0
        self.error_code: int | None = None
        self.error_register: int | None = None
        self.emcy: list[dict[str, Any]] = []
        self.pdo_counts: dict[int, int] = {}
        self._subscriptions: list[tuple[int, Callable]] = []
        self._subscribe(0x700 + node.id, self._heartbeat)
        self._subscribe(0x080 + node.id, self._emcy)
        for number in range(1, 5):
            cob_id = node.tpdo[number].cob_id
            self.pdo_counts[cob_id] = 0
            self._subscribe(cob_id, self._tpdo)

    def _subscribe(self, can_id: int, callback: Callable) -> None:
        self.network.subscribe(can_id, callback)
        self._subscriptions.append((can_id, callback))

    def close(self) -> None:
        for can_id, callback in self._subscriptions:
            with contextlib.suppress(Exception):
                self.network.unsubscribe(can_id, callback)
        self._subscriptions.clear()

    def _heartbeat(self, _can_id, data, _timestamp) -> None:
        with self.lock:
            self.heartbeat_state = data[0] & 0x7F
            self.last_heartbeat_s = time.monotonic()

    def _emcy(self, _can_id, data, _timestamp) -> None:
        if len(data) < 4:
            return
        with self.lock:
            self.emcy.append({
                "t": round(time.monotonic() - self.started, 3),
                "code": int.from_bytes(data[0:2], "little"),
                "register": data[2],
                "errorBit": data[3],
                "raw": bytes(data).hex(),
            })

    def _tpdo(self, can_id, data, _timestamp) -> None:
        with self.lock:
            self.pdo_counts[can_id] = self.pdo_counts.get(can_id, 0) + 1
            if len(data) == 5:
                self.error_code = int.from_bytes(data[2:4], "little")
                self.error_register = data[4]
                return
            if len(data) != 7:
                return
            self.statusword = int.from_bytes(data[0:2], "little")
            self.mode_display = int.from_bytes(data[2:3], "little", signed=True)
            self.velocity_units = int.from_bytes(data[3:7], "little", signed=True)
            self.velocity_sample_count += 1

    def velocity_rpm(self) -> float | None:
        with self.lock:
            if self.velocity_units is None:
                return None
            return self.velocity_units / VELOCITY_UNITS_PER_RPM

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            age = (None if self.last_heartbeat_s is None
                   else time.monotonic() - self.last_heartbeat_s)
            return {
                "heartbeat": self.heartbeat_state,
                "heartbeatAgeS": age,
                "statusword": self.statusword,
                "state": (statusword_state(self.statusword)
                          if self.statusword is not None else None),
                "modeDisplay": self.mode_display,
                "velocityRpm": (self.velocity_units / VELOCITY_UNITS_PER_RPM
                                if self.velocity_units is not None else None),
                "velocitySamples": self.velocity_sample_count,
                "errorCode": self.error_code,
                "errorRegister": self.error_register,
                "pdoCounts": dict(self.pdo_counts),
                "emcyCount": len(self.emcy),
            }

    def emcy_since(self, start: int) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.emcy[start:])


class Cia402Drive:
    """One CiA 402 profile-velocity axis on a bus the caller owns.

    All methods block (SDO round trips, state waits); call them from a worker
    thread, never from the GUI thread.
    """

    def __init__(self, bus, node_id: int, eds: str | Path,
                 sdo_timeout_s: float = 1.0, max_rpm: float = 1000.0):
        eds = Path(eds)
        if not eds.is_file():
            raise FileNotFoundError(eds)
        if not 1 <= node_id <= 127:
            raise ValueError("node id must be 1..127")
        serialise_bus_writes(bus)
        self.network = canopen.Network(bus)
        network_send = self.network.send_message

        def send_message(can_id, data, remote=False):
            # Before Network.send_message takes its send_lock, so the wait
            # never holds up the SYNC thread.
            if _sdo_request(can_id):
                hold_for_quiet(bus)
            return network_send(can_id, data, remote)

        self.network.send_message = send_message
        self.node = BaseNode402(node_id, str(eds))
        self.network.add_node(self.node)
        self.node.sdo.RESPONSE_TIMEOUT = sdo_timeout_s
        self.max_rpm = float(max_rpm)
        self.monitor: WireMonitor | None = None
        self.sync_producer: NonBunchingSyncProducer | None = None
        self.master_heartbeat = None
        self.master_node_id: int | None = MASTER_NODE_ID
        self.master_heartbeat_s: float | None = MASTER_HEARTBEAT_S
        self.device_heartbeat_timeout_s: float | None = 1.0
        self.sync_period_s = 0.010
        self.target_rpm = 0.0
        self.communication_started = False
        self._rpdo_started = False
        self._pdo_setup_done = False
        self._timer = None
        self._lock = threading.RLock()
        # Commands run one at a time under _lock.  interrupt() (any thread)
        # asks for a quick stop now: the ramp wait of a running or queued
        # Servo OFF / Stop Comm ends in an inline quick stop instead of
        # waiting up to 10 s.  The request stays pending until a quick stop
        # has run (inline or the queued Quick Stop), so it cannot be lost.
        self._quick_stop_requested = threading.Event()
        # Non-zero targets only between a successful Servo ON and the next
        # stop command.  inhibit_motion() (any thread) withdraws it and bumps
        # a generation, so a Servo ON finishing afterwards cannot re-allow
        # motion; the check and the RPDO write share _motion_lock.
        self._motion_lock = threading.Lock()
        self._motion_allowed = False
        self._motion_generation = 0

    # ---- SDO -------------------------------------------------------------
    def _variable(self, index: int, subindex: int = 0):
        entry = self.node.sdo[index]
        try:
            return entry[subindex]
        except TypeError:
            if subindex != 0:
                raise
            return entry

    def read_raw(self, index: int, subindex: int = 0):
        variable = self._variable(index, subindex)
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                data = bytes(self.node.sdo.upload(index, subindex))
                return variable.od.decode_raw(data), data
            except SdoCommunicationError as exc:
                last_error = exc
                time.sleep(0.1)
        raise last_error

    def read_int(self, index: int, subindex: int = 0) -> int:
        return int(self.read_raw(index, subindex)[0])

    def write_raw(self, index: int, subindex: int, value: Any) -> None:
        """Write once; a parameter write is repeated once on a lost frame.

        A timeout almost always means the request never reached the drive
        (see QUIET_AFTER_SYNC_S), and writing the same parameter twice is
        harmless.  Command objects are never repeated: a lost response would
        execute them twice.
        """
        variable = self._variable(index, subindex)
        try:
            variable.raw = value
        except SdoCommunicationError:
            if not write_retry_safe(index):
                raise
            time.sleep(0.05)
            variable.raw = value

    def describe(self, index: int, subindex: int = 0) -> dict[str, Any]:
        od = self._variable(index, subindex).od
        return {"name": od.name, "dataType": od.data_type,
                "access": od.access_type, "unit": getattr(od, "unit", ""),
                "default": od.default}

    def parse_value(self, index: int, subindex: int, text: str):
        """Text from the GUI to the object's raw type (0x.. hex accepted)."""
        od = self._variable(index, subindex).od
        text = text.strip()
        if od.data_type in canopen.objectdictionary.INTEGER_TYPES:
            return int(text, 0)
        if od.data_type in canopen.objectdictionary.FLOAT_TYPES:
            value = float(text)
            if not math.isfinite(value):
                raise ValueError("value must be finite")
            return value
        if od.data_type == canopen.objectdictionary.VISIBLE_STRING:
            return text
        if od.data_type == canopen.objectdictionary.OCTET_STRING:
            return bytes.fromhex(text)
        raise ValueError("unsupported data type 0x%X" % od.data_type)

    # ---- NMT -------------------------------------------------------------
    def nmt(self, state: str) -> None:
        """Raw NMT command; refused while this master drives the axis."""
        if self.communication_started and state != "PRE-OPERATIONAL":
            raise RuntimeError("stop communication first")
        monitor = self.monitor
        if monitor is not None:
            # The last heartbeat no longer tells the NMT state.
            with monitor.lock:
                monitor.heartbeat_state = None
        if state == "RESET":
            self.node.nmt.send_command(0x81)
        elif state == "RESET COMMUNICATION":
            self.node.nmt.send_command(0x82)
        else:
            self.node.nmt.state = state

    def identity(self) -> dict[str, Any]:
        """Identity objects.  A node in NMT STOPPED does not serve SDO, so an
        idle master first moves it to PRE-OPERATIONAL (never enables the drive)."""
        if not self.communication_started:
            self.node.nmt.state = "PRE-OPERATIONAL"
            time.sleep(0.1)
        result = {}
        for key, (index, sub) in {
                "deviceType": (0x1000, 0), "vendorId": (0x1018, 1),
                "productCode": (0x1018, 2), "revision": (0x1018, 3),
                "serial": (0x1018, 4)}.items():
            with contextlib.suppress(Exception):
                result[key] = self.read_int(index, sub)
        with contextlib.suppress(Exception):
            result["softwareVersion"] = str(self.read_raw(0x100A)[0])
        with contextlib.suppress(Exception):
            sw = self.read_int(0x6041)
            result["statusword"] = sw
            result["state"] = statusword_state(sw)
        with contextlib.suppress(Exception):
            result["errorRegister"] = self.read_int(0x1001)
        return result

    # ---- communication ----------------------------------------------------
    @staticmethod
    def wait_for(predicate: Callable[[], bool], timeout_s: float,
                 period_s: float = 0.01) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(period_s)
        return False

    def _sdo_state(self) -> str:
        return statusword_state(self.read_int(0x6041))

    def _transmit_rpdo_before_sync(self) -> None:
        if self._rpdo_started:
            self.node.rpdo[1].transmit()

    def start_communication(self, recover_fault: bool = False) -> dict[str, Any]:
        """PRE-OP configuration, heartbeat + SYNC, then NMT OPERATIONAL.

        The shaft stays disabled.  A latched FAULT is refused unless
        ``recover_fault`` (an explicit Fault Reset by the user).
        """
        with self._lock:
            self.inhibit_motion()
            if self.communication_started:
                return self.monitor.snapshot()
            node, network = self.node, self.network
            node.nmt.state = "PRE-OPERATIONAL"
            time.sleep(0.2)
            if not self._pdo_setup_done:
                # Reads the PDO maps by SDO and subscribes the TPDOs; doing it
                # again would stack duplicate callbacks.
                node.setup_402_state_machine()
                self._pdo_setup_done = True
            if (node.rpdo[1].cob_id, node.tpdo[1].cob_id) != (0x200 + node.id, 0x180 + node.id):
                raise RuntimeError("EDS/device PDO COB-ID mismatch: RPDO1=0x%03X TPDO1=0x%03X"
                                   % (node.rpdo[1].cob_id, node.tpdo[1].cob_id))
            if self.monitor is None:
                self.monitor = WireMonitor(network, node)
            # Clear any stale enabling command by SDO while still PRE-OP.
            node.sdo[0x6040].raw = 0
            if not self.wait_for(lambda: self._sdo_state() in ("SWITCH ON DISABLED", "FAULT"), 2.0):
                raise TimeoutError("drive did not disable in PRE-OP")
            node.sdo[0x6060].raw = PROFILE_VELOCITY
            node.sdo[0x60FF].raw = 0
            self.target_rpm = 0.0
            node.rpdo[1]["Controlword"].raw = 0
            node.rpdo[1]["Modes of operation"].raw = PROFILE_VELOCITY
            node.rpdo[1]["Target velocity"].raw = 0
            self.sync_period_s = self.read_int(0x1006) / 1e6
            if not 0.010 <= self.sync_period_s <= 1.0:
                raise ValueError("unsupported active SYNC period %.4f s" % self.sync_period_s)
            (self.master_node_id, self.master_heartbeat_s,
             self.device_heartbeat_timeout_s) = heartbeat_config(
                self.read_int(0x1016, 1), self.read_int(0x1017), node.id)
            if self.device_heartbeat_timeout_s is None:
                raise ValueError("device heartbeat (0x1017) is disabled; NMT state cannot be confirmed")

            self._timer = high_resolution_timer()
            self._timer.__enter__()
            self._rpdo_started = True
            self._start_master_heartbeat()
            self.sync_producer = NonBunchingSyncProducer(
                network, self.sync_period_s, self._transmit_rpdo_before_sync)
            self.sync_producer.start()
            self.communication_started = True
            try:
                deadline = time.monotonic() + 2.0
                state = self._sdo_state()
                while state == "FAULT REACTION ACTIVE" and time.monotonic() < deadline:
                    time.sleep(0.05)
                    state = self._sdo_state()
                if state == "FAULT":
                    if not recover_fault:
                        raise RuntimeError("drive is in FAULT: use Fault Reset")
                    self._fault_reset_sdo()
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if self.read_int(0x1001) == 0:
                        node.nmt.state = "OPERATIONAL"
                        if self.wait_for(lambda: self.monitor.heartbeat_state == NMT_OPERATIONAL,
                                         self.device_heartbeat_timeout_s):
                            return self.monitor.snapshot()
                    time.sleep(0.1)
                raise TimeoutError("node did not reach NMT OPERATIONAL with 0x1001 clear")
            except BaseException:
                self.stop_communication()
                raise

    def _start_master_heartbeat(self) -> None:
        if self.master_heartbeat is None and self.master_node_id is not None:
            self.master_heartbeat = self.network.send_periodic(
                0x700 + self.master_node_id, [NMT_OPERATIONAL], self.master_heartbeat_s)

    def _stop_master_heartbeat(self) -> None:
        if self.master_heartbeat is not None:
            with contextlib.suppress(Exception):
                self.master_heartbeat.stop()
            self.master_heartbeat = None

    def _operational(self) -> bool:
        """OPERATIONAL by a heartbeat that is still current.

        A heartbeat older than the device timeout (lost frames, or a dead
        receive thread) does not count: the stop commands then take the SDO
        path instead of an RPDO the drive may no longer act on.
        """
        monitor = self.monitor
        if not (self.communication_started and monitor is not None
                and monitor.heartbeat_state == NMT_OPERATIONAL):
            return False
        # Synchronous RPDO1 takes effect only at a SYNC: with the SYNC thread
        # dead an RPDO command would never be applied, so use SDO.
        producer = self.sync_producer
        if producer is not None and producer.error is not None:
            return False
        last = getattr(monitor, "last_heartbeat_s", None)
        timeout = self.device_heartbeat_timeout_s
        if last is None or timeout is None:
            return last is not None
        return time.monotonic() - last <= timeout

    def _require_operational(self) -> None:
        if not self._operational():
            raise RuntimeError("start communication first (NMT OPERATIONAL)")

    def _request_state(self, state: str) -> str:
        self.node.state = state
        return self.node.state

    # ---- interruption -----------------------------------------------------
    def interrupt(self) -> None:
        """Request a quick stop now (thread-safe, does not block)."""
        self._quick_stop_requested.set()

    def inhibit_motion(self) -> int:
        """Refuse non-zero targets until the next Servo ON (thread-safe)."""
        with self._motion_lock:
            self._motion_allowed = False
            self._motion_generation += 1
            return self._motion_generation

    def _wait_interruptible(self, predicate: Callable[[], bool], timeout_s: float,
                            period_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._quick_stop_requested.is_set():
                raise OperationInterrupted("quick stop requested")
            if predicate():
                return True
            self._quick_stop_requested.wait(period_s)
        return False

    # ---- drive commands ---------------------------------------------------
    def servo_on(self) -> str:
        with self._lock:
            generation = self.inhibit_motion()
            # A Servo ON is a fresh request: an old unconsumed quick-stop
            # request (whose Quick Stop never ran) must not stop it later.
            self._quick_stop_requested.clear()
            self._require_operational()
            self.set_velocity_rpm(0.0)
            for state in ("READY TO SWITCH ON", "SWITCHED ON", "OPERATION ENABLED"):
                reached = self._request_state(state)
                if reached != state:
                    raise RuntimeError("state %s requested, %s reached" % (state, reached))
            with self._motion_lock:
                # Not if a stop was clicked while this Servo ON ran.
                if self._motion_generation == generation:
                    self._motion_allowed = True
            return reached

    def set_velocity_rpm(self, rpm: float) -> float:
        """Target velocity through RPDO1 (committed at the next SYNC)."""
        if not math.isfinite(rpm) or abs(rpm) > self.max_rpm:
            raise ValueError("|target| must be <= %.0f rpm" % self.max_rpm)
        with self._motion_lock:
            if rpm != 0.0 and not self._motion_allowed:
                raise RuntimeError("Servo ON first (a stop command is active)")
            self._require_operational()
            self.node.rpdo[1]["Target velocity"].raw = int(round(rpm * VELOCITY_UNITS_PER_RPM))
            self.target_rpm = float(rpm)
            return self.target_rpm

    def wait_speed(self, target_rpm: float, tolerance_rpm: float, timeout_s: float,
                   interruptible: bool = False) -> bool:
        def reached():
            actual = self.monitor.velocity_rpm()
            return actual is not None and abs(actual - target_rpm) <= tolerance_rpm
        if interruptible:
            return self._wait_interruptible(reached, timeout_s, 0.02)
        return self.wait_for(reached, timeout_s, 0.02)

    def _set_rpdo(self, target_units: int | None = None,
                  controlword: int | None = None) -> None:
        """Set RPDO1 fields (sent before the next SYNC); errors ignored."""
        with contextlib.suppress(Exception):
            if target_units is not None:
                self.node.rpdo[1]["Target velocity"].raw = target_units
            if controlword is not None:
                self.node.rpdo[1]["Controlword"].raw = controlword

    # The SDO stop paths also keep the cyclic RPDO in step with the command:
    # with a stale heartbeat the drive may still be OPERATIONAL and acting on
    # RPDO1, which would otherwise overwrite the SDO command at the next SYNC
    # (and a later return to OPERATIONAL must not re-enable it).  The target
    # goes to zero first and the controlword follows the SDO command, so the
    # ramp of Servo OFF and the quick-stop deceleration are kept.

    def _servo_off_sdo(self) -> str:
        """Servo OFF without a current OPERATIONAL heartbeat (never started,
        fell to PRE-OP, or heartbeat lost): zero target, wait for the ramp,
        disable."""
        self.target_rpm = 0.0
        self._set_rpdo(target_units=0)
        self.node.sdo[0x60FF].raw = 0
        try:
            self._wait_interruptible(
                lambda: abs(self.read_int(0x606C)) / VELOCITY_UNITS_PER_RPM <= STANDSTILL_RPM,
                SERVO_OFF_RAMP_TIMEOUT_S, 0.05)
        except OperationInterrupted:
            return self._quick_stop_now()
        except Exception:
            pass   # velocity unreadable: disable without waiting, as before
        if self._sdo_state() == "FAULT":
            self._set_rpdo(controlword=0)
            return "FAULT"
        self._set_rpdo(controlword=0)
        self.node.sdo[0x6040].raw = 0
        self.wait_for(lambda: self._sdo_state() in ("SWITCH ON DISABLED", "FAULT"), 2.0, 0.05)
        return self._sdo_state()

    def servo_off(self) -> str:
        """Ramp to zero, then SWITCH ON DISABLED (RPDO in OP, SDO otherwise).

        interrupt() during the ramp wait ends it in a quick stop (same path
        choice as quick_stop), so the drive is disabled either way."""
        with self._lock:
            self.inhibit_motion()
            if not self._operational():
                return self._servo_off_sdo()
            self.set_velocity_rpm(0.0)
            try:
                self.wait_speed(0.0, STANDSTILL_RPM, SERVO_OFF_RAMP_TIMEOUT_S, interruptible=True)
            except OperationInterrupted:
                return self._quick_stop_now()
            if self.node.state == "FAULT":
                return "FAULT"
            return self._request_state("SWITCH ON DISABLED")

    def _quick_stop_rpdo(self) -> str:
        self.node.controlword = 0x0002
        self.wait_for(lambda: self.node.state in ("SWITCH ON DISABLED", "FAULT"), 5.0)
        self.target_rpm = 0.0
        self.node.rpdo[1]["Target velocity"].raw = 0
        return self.node.state

    def _stopped_and_disabled(self) -> bool:
        """A current heartbeat says NMT STOPPED (no SDO/PDO accepted) and the
        last statusword seen says the power stage is off.  Anything less
        certain (NMT-stopped while enabled, a disable that failed) keeps the
        SDO quick stop, whose failure the user then sees."""
        monitor = self.monitor
        if monitor is None or monitor.heartbeat_state != NMT_STOPPED:
            return False
        last = getattr(monitor, "last_heartbeat_s", None)
        timeout = self.device_heartbeat_timeout_s or 1.0
        if last is None or time.monotonic() - last > timeout:
            return False
        statusword = getattr(monitor, "statusword", None)
        return statusword is not None and statusword_state(statusword) in (
            "SWITCH ON DISABLED", "READY TO SWITCH ON", "NOT READY TO SWITCH ON", "FAULT")

    def _quick_stop_now(self) -> str:
        """Quick stop by RPDO in OP, by SDO otherwise; spends the request."""
        self._quick_stop_requested.clear()
        self.inhibit_motion()
        if self._operational():
            return self._quick_stop_rpdo()
        if not self.communication_started and self._stopped_and_disabled():
            # After Stop Comm: disabled before NMT STOPPED, and a STOPPED
            # node answers no SDO.  Report instead of a 2 s SDO timeout.
            return "NMT STOPPED"
        self.target_rpm = 0.0
        self._set_rpdo(target_units=0, controlword=0x0002)
        self.node.sdo[0x6040].raw = 0x0002
        self.wait_for(lambda: self._sdo_state() in ("SWITCH ON DISABLED", "FAULT"),
                      5.0, 0.05)
        return self._sdo_state()

    def quick_stop(self) -> str:
        """Quick stop (RPDO in OP, SDO otherwise)."""
        with self._lock:
            return self._quick_stop_now()

    def _fault_reset_sdo(self) -> str:
        self.node.sdo[0x6040].raw = 0x0080
        time.sleep(0.1)
        self.node.sdo[0x6040].raw = 0x0000
        self.wait_for(lambda: self._sdo_state() == "SWITCH ON DISABLED"
                      and self.read_int(0x1001) == 0, 3.0, 0.05)
        return self._sdo_state()

    def fault_reset(self) -> str:
        """Single-shot fault reset edge (RPDO in OP, SDO otherwise)."""
        with self._lock:
            self.inhibit_motion()
            if self._operational():
                self.node.rpdo[1]["Target velocity"].raw = 0
                self.target_rpm = 0.0
                self.node.rpdo[1]["Controlword"].raw = 0x0080
                time.sleep(0.1)
                self.node.rpdo[1]["Controlword"].raw = 0x0000
                self.wait_for(lambda: self.node.state != "FAULT", 2.0)
                return self.node.state
            return self._fault_reset_sdo()

    def stop_communication(self) -> dict[str, Any]:
        """Zero speed, disable, NMT STOPPED, then withdraw SYNC/heartbeat.

        interrupt() during the ramp wait turns it into a quick stop; the rest
        of the sequence runs as usual."""
        with self._lock:
            self.inhibit_motion()
            result: dict[str, Any] = {}
            if not (self.communication_started or self._rpdo_started):
                # Already stopped (e.g. the automatic Stop Comm after a SYNC
                # failure and the user's click): a STOPPED node answers no SDO.
                result["state"] = "already stopped"
                return result
            node = self.node
            try:
                if self._rpdo_started and self._operational():
                    self.set_velocity_rpm(0.0)
                    try:
                        result["stopped"] = self.wait_speed(
                            0.0, STANDSTILL_RPM, STOP_COMM_RAMP_TIMEOUT_S, interruptible=True)
                    except OperationInterrupted:
                        result["quickStop"] = self._quick_stop_now()
                    if node.state != "FAULT":
                        result["state"] = self._request_state("SWITCH ON DISABLED")
                    else:
                        result["state"] = "FAULT"
                else:
                    self.target_rpm = 0.0
                    self._set_rpdo(target_units=0, controlword=0)
                    node.sdo[0x60FF].raw = 0
                    node.sdo[0x6040].raw = 0
                    time.sleep(0.2)
                    result["state"] = self._sdo_state()
            except Exception as exc:
                result["driveError"] = str(exc)
            self._rpdo_started = False
            try:
                node.nmt.state = "STOPPED"
                if self.monitor is not None and self.device_heartbeat_timeout_s:
                    result["nmtStopped"] = self.wait_for(
                        lambda: self.monitor.heartbeat_state == NMT_STOPPED,
                        self.device_heartbeat_timeout_s)
            except Exception as exc:
                result["nmtError"] = str(exc)
            if self.sync_producer is not None:
                self.sync_producer.stop()
                result["sync"] = self.sync_producer.stats()
                self.sync_producer = None
            self._stop_master_heartbeat()
            if self._timer is not None:
                with contextlib.suppress(Exception):
                    self._timer.__exit__(None, None, None)
                self._timer = None
            self.communication_started = False
            self.target_rpm = 0.0
            return result

    def close(self) -> dict[str, Any]:
        """Safe stop if needed, then detach from the bus (the bus stays open)."""
        # _rpdo_started too: start_communication can fail between starting
        # the heartbeat/SYNC and setting communication_started.
        result = (self.stop_communication()
                  if self.communication_started or self._rpdo_started else {})
        if self.monitor is not None:
            self.monitor.close()
        with contextlib.suppress(Exception):
            self.node.pdo.stop()
        # canopen.Network.disconnect() would shut the GUI's bus down: only
        # drop the reference here.
        self.network.bus = None
        return result

    def sync_stats(self) -> dict[str, Any] | None:
        # One read: stop_communication() clears it from the worker thread.
        producer = self.sync_producer
        return producer.stats() if producer is not None else None
