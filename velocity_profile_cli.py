"""Stream an MSTG motor velocity profile from CSV over CAN.

The default protocol settings match ``CAN_MSTG_Rev.3.0_common.dbc``:

* DBC message: ID00_01_CMD_CTRL_VEL
* target node ID: 1
* transmit arbitration ID: (node_id << 6) | 0x01 == 0x041
* period: 10 ms

This is a best-effort userspace scheduler, not a hard real-time controller.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import math
import re
import sys
import time
from typing import Sequence

import can
import cantools

from can_adapter import build_bus_kwargs, default_channel


MESSAGE_NAME = "ID00_01_CMD_CTRL_VEL"
FUNCTION_REQUEST_MESSAGE_NAME = "ID00_04_CMD_FUNC_EN"
SERVO_STATE_RESPONSE_MESSAGE_NAME = "ID00_19_RSP_SRV_STATE"
PPK_STATUS_RESPONSE_MESSAGE_NAME = "ID00_62_RSP_PPK_STATUS"
SPEED_SIGNAL_NAME = "CMD_VEL"
ALIVE_COUNTER_SIGNAL_NAME = "ALIVE_CNT"
SERVO_OFF_STATE = 0
DEFAULT_DBC_PATH = (
    Path(__file__).resolve().parent / "dist" / "CAN_MSTG_Rev.3.0_common.dbc"
)

SPEED_COLUMN_ALIASES = {
    "speed_rpm",
    "velocity_rpm",
    "cmd_vel",
    "velocity",
    "speed",
    "rpm",
    "속도_rpm",
    "속도",
}
TIME_COLUMN_ALIASES = {"time_ms", "timestamp_ms", "t_ms", "시간_ms"}
CANABLE_SLCAN_INTERFACE_ALIASES = {
    "canable",
    "canable-slcan",
    "canable_slcan",
}


class VelocityProfileError(ValueError):
    """Raised when the DBC, CSV, or CLI configuration is invalid."""


@dataclass(frozen=True)
class VelocityProfile:
    speeds_rpm: tuple[int, ...]
    rounded_value_count: int = 0

    @property
    def minimum_rpm(self) -> int:
        return min(self.speeds_rpm)

    @property
    def maximum_rpm(self) -> int:
        return max(self.speeds_rpm)


@dataclass
class TransmissionStats:
    profile_frames: int = 0
    shutdown_frames: int = 0
    servo_state_requests: int = 0
    servo_off_confirmed: bool = False
    schedule_resets: int = 0
    maximum_lateness_ms: float = 0.0

    @property
    def total_frames(self) -> int:
        return self.profile_frames + self.shutdown_frames + self.servo_state_requests


@dataclass(frozen=True)
class ServoState:
    state: int
    mode: int
    error: bool
    warning: bool


def _normalized_column_name(value: str) -> str:
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def normalize_can_interface(value: str) -> str:
    """Map user-facing CANable SLCAN names to python-can's backend name."""
    normalized = value.strip().lower()
    if normalized in CANABLE_SLCAN_INTERFACE_ALIASES:
        return "slcan"
    return normalized


def _parse_decimal(value: str, *, row_number: int, column_name: str) -> Decimal:
    try:
        number = Decimal(value.strip())
    except (InvalidOperation, AttributeError) as exc:
        raise VelocityProfileError(
            f"CSV row {row_number}: {column_name}={value!r} is not numeric."
        ) from exc
    if not number.is_finite():
        raise VelocityProfileError(
            f"CSV row {row_number}: {column_name} must be a finite number."
        )
    return number


def _select_dialect(lines: Sequence[str]) -> csv.Dialect:
    sample = "\n".join(lines[:50])
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        return csv.excel


def load_velocity_profile(
    csv_path: Path,
    *,
    period_ms: float = 10.0,
    speed_column: str | None = None,
) -> VelocityProfile:
    """Load a one-sample-per-period CSV velocity profile.

    Supported files either have a recognized velocity header (for example
    ``speed_rpm`` or ``CMD_VEL``), or contain a single headerless column.  An
    optional ``time_ms`` column is validated against the selected period; it
    does not change the scheduler period.
    """
    path = Path(csv_path)
    if not path.is_file():
        raise VelocityProfileError(f"CSV profile not found: {path}")
    if period_ms <= 0:
        raise VelocityProfileError("The transmit period must be greater than 0 ms.")

    try:
        source_lines = path.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError as exc:
        raise VelocityProfileError(
            f"CSV profile must be UTF-8 encoded: {path}"
        ) from exc

    active_lines = [
        (line_number, line)
        for line_number, line in enumerate(source_lines, start=1)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not active_lines:
        raise VelocityProfileError(f"CSV profile contains no data: {path}")

    dialect = _select_dialect([line for _, line in active_lines])
    parsed_rows: list[tuple[int, list[str]]] = []
    for line_number, line in active_lines:
        try:
            row = next(csv.reader([line], dialect=dialect))
        except csv.Error as exc:
            raise VelocityProfileError(f"CSV row {line_number}: {exc}") from exc
        parsed_rows.append((line_number, [cell.strip() for cell in row]))

    first_line_number, first_row = parsed_rows[0]
    normalized_first_row = [_normalized_column_name(cell) for cell in first_row]
    requested_column = (
        _normalized_column_name(speed_column) if speed_column is not None else None
    )

    if requested_column is not None:
        if requested_column not in normalized_first_row:
            raise VelocityProfileError(
                f"CSV header has no {speed_column!r} column (row {first_line_number})."
            )
        has_header = True
        speed_index = normalized_first_row.index(requested_column)
    else:
        matching_speed_columns = [
            index
            for index, name in enumerate(normalized_first_row)
            if name in SPEED_COLUMN_ALIASES
        ]
        if matching_speed_columns:
            has_header = True
            speed_index = matching_speed_columns[0]
        else:
            # A headerless profile is intentionally limited to one column so
            # that a timestamp cannot be mistaken for a velocity command.
            if len(first_row) != 1:
                raise VelocityProfileError(
                    "CSV needs a speed header (for example speed_rpm or CMD_VEL)."
                )
            _parse_decimal(
                first_row[0], row_number=first_line_number, column_name="speed_rpm"
            )
            has_header = False
            speed_index = 0

    time_index: int | None = None
    if has_header:
        for index, name in enumerate(normalized_first_row):
            if name in TIME_COLUMN_ALIASES:
                time_index = index
                break

    data_rows = parsed_rows[1:] if has_header else parsed_rows
    if not data_rows:
        raise VelocityProfileError(f"CSV profile contains no velocity samples: {path}")

    speeds: list[int] = []
    rounded_value_count = 0
    initial_time_ms: Decimal | None = None
    expected_period = Decimal(str(period_ms))
    for sample_index, (line_number, row) in enumerate(data_rows):
        if speed_index >= len(row) or not row[speed_index]:
            raise VelocityProfileError(
                f"CSV row {line_number}: velocity value is missing."
            )
        source_speed = _parse_decimal(
            row[speed_index], row_number=line_number, column_name="speed_rpm"
        )
        rounded_speed = source_speed.to_integral_value(rounding=ROUND_HALF_UP)
        if rounded_speed != source_speed:
            rounded_value_count += 1
        speeds.append(int(rounded_speed))

        if time_index is not None:
            if time_index >= len(row) or not row[time_index]:
                raise VelocityProfileError(
                    f"CSV row {line_number}: time_ms value is missing."
                )
            source_time = _parse_decimal(
                row[time_index], row_number=line_number, column_name="time_ms"
            )
            if initial_time_ms is None:
                initial_time_ms = source_time
            expected_time = initial_time_ms + expected_period * sample_index
            if abs(source_time - expected_time) > Decimal("0.001"):
                raise VelocityProfileError(
                    f"CSV row {line_number}: time_ms must advance by {period_ms:g} ms "
                    f"(expected {expected_time}, got {source_time})."
                )

    return VelocityProfile(tuple(speeds), rounded_value_count)


class VelocityMessageEncoder:
    """Validate the MSTG velocity command and encode its physical values."""

    def __init__(self, dbc_path: Path, node_id: int) -> None:
        path = Path(dbc_path)
        if not path.is_file():
            raise VelocityProfileError(f"DBC file not found: {path}")
        if not 1 <= node_id <= 31:
            raise VelocityProfileError("Motor node ID must be in the range 1..31.")

        try:
            self.database = cantools.database.load_file(str(path))
            self.message = self.database.get_message_by_name(MESSAGE_NAME)
            self.function_request_message = self.database.get_message_by_name(
                FUNCTION_REQUEST_MESSAGE_NAME
            )
            self.servo_state_response_message = self.database.get_message_by_name(
                SERVO_STATE_RESPONSE_MESSAGE_NAME
            )
            self.ppk_status_response_message = self.database.get_message_by_name(
                PPK_STATUS_RESPONSE_MESSAGE_NAME
            )
        except Exception as exc:
            raise VelocityProfileError(f"Failed to load required DBC messages: {exc}") from exc

        required_signals = {
            SPEED_SIGNAL_NAME,
            ALIVE_COUNTER_SIGNAL_NAME,
            "EN",
            "ALIVE_MODE",
            "COG_MODE",
        }
        signal_names = {signal.name for signal in self.message.signals}
        missing_signals = sorted(required_signals - signal_names)
        if missing_signals:
            raise VelocityProfileError(
                f"DBC message {MESSAGE_NAME} is missing signals: {', '.join(missing_signals)}"
            )
        for dbc_message in (
            self.message,
            self.function_request_message,
            self.servo_state_response_message,
            self.ppk_status_response_message,
        ):
            if not 0 <= dbc_message.frame_id <= 0x3F:
                raise VelocityProfileError(
                    f"DBC base frame ID for {dbc_message.name} must fit in 6 bits, "
                    f"got 0x{dbc_message.frame_id:X}."
                )

        self.dbc_path = path.resolve()
        self.node_id = node_id
        self.arbitration_id = self._node_arbitration_id(self.message)
        self.function_request_arbitration_id = self._node_arbitration_id(
            self.function_request_message
        )
        self.servo_state_response_arbitration_id = self._node_arbitration_id(
            self.servo_state_response_message
        )
        self.ppk_status_response_arbitration_id = self._node_arbitration_id(
            self.ppk_status_response_message
        )
        self.speed_signal = self.message.get_signal_by_name(SPEED_SIGNAL_NAME)

    def _node_arbitration_id(self, message) -> int:
        return (self.node_id << 6) | (message.frame_id & 0x3F)

    def validate_speed(self, speed_rpm: int) -> None:
        minimum = self.speed_signal.minimum
        maximum = self.speed_signal.maximum
        if minimum is not None and speed_rpm < minimum:
            raise VelocityProfileError(
                f"Velocity {speed_rpm} RPM is below the DBC minimum {minimum:g} RPM."
            )
        if maximum is not None and speed_rpm > maximum:
            raise VelocityProfileError(
                f"Velocity {speed_rpm} RPM is above the DBC maximum {maximum:g} RPM."
            )

    def build_message(
        self,
        speed_rpm: int,
        alive_counter: int,
        *,
        cog_mode: bool = False,
        enabled: bool = True,
    ) -> can.Message:
        self.validate_speed(speed_rpm)
        if not 0 <= alive_counter <= 255:
            raise VelocityProfileError("Alive counter must be in the range 0..255.")

        signal_values = {signal.name: 0 for signal in self.message.signals}
        signal_values.update(
            {
                SPEED_SIGNAL_NAME: speed_rpm,
                ALIVE_COUNTER_SIGNAL_NAME: alive_counter,
                "COG_MODE": int(cog_mode),
                "ALIVE_MODE": 0,
                "EN": int(enabled),
            }
        )
        try:
            payload = self.message.encode(signal_values, scaling=True, strict=True)
        except (ValueError, KeyError, cantools.database.errors.EncodeError) as exc:
            raise VelocityProfileError(
                f"Failed to encode {speed_rpm} RPM: {exc}"
            ) from exc

        return can.Message(
            arbitration_id=self.arbitration_id,
            data=payload,
            is_extended_id=False,
            check=True,
        )

    def build_servo_state_request(self) -> can.Message:
        signal_values = {
            signal.name: 0 for signal in self.function_request_message.signals
        }
        signal_values["GET_SRV_STATE"] = 1
        try:
            payload = self.function_request_message.encode(
                signal_values, scaling=True, strict=True
            )
        except (ValueError, KeyError, cantools.database.errors.EncodeError) as exc:
            raise VelocityProfileError(
                f"Failed to encode the servo-state request: {exc}"
            ) from exc
        return can.Message(
            arbitration_id=self.function_request_arbitration_id,
            data=payload,
            is_extended_id=False,
            check=True,
        )

    def decode_servo_state(self, message: can.Message) -> ServoState | None:
        if message.arbitration_id != self.servo_state_response_arbitration_id:
            return None
        try:
            decoded = self.servo_state_response_message.decode(
                message.data, decode_choices=False
            )
        except (
            ValueError,
            KeyError,
            cantools.database.errors.DecodeError,
        ) as exc:
            raise VelocityProfileError(
                f"Failed to decode the servo-state response: {exc}"
            ) from exc
        return ServoState(
            state=int(decoded["SRV_State"]),
            mode=int(decoded["SRV_Mode"]),
            error=bool(decoded["ErrState"]),
            warning=bool(decoded["WarnState"]),
        )

    def decode_ppk_status(self, message: can.Message) -> dict | None:
        if message.arbitration_id != self.ppk_status_response_arbitration_id:
            return None
        try:
            return self.ppk_status_response_message.decode(
                message.data, decode_choices=False
            )
        except (
            ValueError,
            KeyError,
            cantools.database.errors.DecodeError,
        ) as exc:
            raise VelocityProfileError(
                f"Failed to decode the PPK status response: {exc}"
            ) from exc


class PeriodicDeadline:
    """Schedule periodic work against absolute monotonic deadlines."""

    def __init__(self, period_seconds: float) -> None:
        if period_seconds <= 0:
            raise ValueError("period_seconds must be positive")
        self.period_seconds = period_seconds
        self.next_deadline: float | None = None
        self.resets = 0
        self.maximum_lateness_seconds = 0.0

    def wait(self) -> float:
        now = time.perf_counter()
        if self.next_deadline is None:
            self.next_deadline = now
        elif now - self.next_deadline >= self.period_seconds:
            # Do not emit a burst of frames after a long OS scheduling stall.
            self.maximum_lateness_seconds = max(
                self.maximum_lateness_seconds, now - self.next_deadline
            )
            self.next_deadline = now
            self.resets += 1

        remaining = self.next_deadline - now
        if remaining > 0:
            time.sleep(remaining)
        actual_time = time.perf_counter()
        lateness = max(0.0, actual_time - self.next_deadline)
        self.maximum_lateness_seconds = max(
            self.maximum_lateness_seconds, lateness
        )
        self.next_deadline += self.period_seconds
        return actual_time


class VelocityProfileTransmitter:
    def __init__(
        self,
        bus: can.BusABC,
        encoder: VelocityMessageEncoder,
        *,
        period_ms: float,
        initial_alive_counter: int = 0,
        cog_mode: bool = False,
        send_timeout_ms: float = 20.0,
        verbose: bool = False,
    ) -> None:
        if not 0 <= initial_alive_counter <= 255:
            raise VelocityProfileError("Initial alive counter must be in 0..255.")
        if send_timeout_ms < 0:
            raise VelocityProfileError("CAN send timeout cannot be negative.")
        self.bus = bus
        self.encoder = encoder
        self.scheduler = PeriodicDeadline(period_ms / 1000.0)
        self.alive_counter = initial_alive_counter
        self.cog_mode = cog_mode
        self.send_timeout_seconds = send_timeout_ms / 1000.0
        self.verbose = verbose
        self.stats = TransmissionStats()
        self.start_time: float | None = None
        self.profile_send_attempted = False

    def _send(self, speed_rpm: int, *, shutdown_frame: bool = False) -> None:
        message = self.encoder.build_message(
            speed_rpm,
            self.alive_counter,
            cog_mode=self.cog_mode,
            enabled=not shutdown_frame,
        )
        # Encode before the deadline so the adapter send begins as close to the
        # requested tick as possible.
        timestamp = self.scheduler.wait()
        if not shutdown_frame:
            # A backend may raise after a transmit attempt.  Remember the
            # attempt independently of the success counter so the caller still
            # tries to issue the final SERVO-disable frames.
            self.profile_send_attempted = True
        self.bus.send(message, timeout=self.send_timeout_seconds)

        if self.start_time is None:
            self.start_time = timestamp
        if self.verbose:
            elapsed_ms = (timestamp - self.start_time) * 1000.0
            payload = " ".join(f"{byte:02X}" for byte in message.data)
            label = "SHUTDOWN" if shutdown_frame else "PROFILE"
            print(
                f"[{label}] t={elapsed_ms:10.3f} ms  RPM={speed_rpm:6d}  "
                f"alive={self.alive_counter:3d}  ID=0x{message.arbitration_id:03X}  "
                f"data={payload}",
                flush=True,
            )

        self.alive_counter = (self.alive_counter + 1) & 0xFF
        if shutdown_frame:
            self.stats.shutdown_frames += 1
        else:
            self.stats.profile_frames += 1

    def stream(
        self,
        profile: VelocityProfile,
        *,
        repeat: int = 1,
        loop_forever: bool = False,
    ) -> None:
        if repeat <= 0:
            raise VelocityProfileError("Repeat count must be greater than 0.")
        completed_repeats = 0
        while loop_forever or completed_repeats < repeat:
            for speed_rpm in profile.speeds_rpm:
                self._send(speed_rpm)
            completed_repeats += 1

    def send_servo_disable(self, frame_count: int) -> None:
        for _ in range(frame_count):
            self._send(0, shutdown_frame=True)

    def wait_for_servo_off(
        self,
        *,
        timeout_ms: float,
        request_period_ms: float = 100.0,
    ) -> ServoState:
        """Poll GET_SRV_STATE until the node reports SRV_OFF without an error."""
        if timeout_ms <= 0 or request_period_ms <= 0:
            raise VelocityProfileError(
                "Servo OFF timeout and request period must be greater than 0 ms."
            )

        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        next_request_time = 0.0
        last_servo_state: ServoState | None = None
        last_ppk_status: dict | None = None

        while True:
            now = time.perf_counter()
            if now >= deadline:
                detail = "no servo-state response"
                if last_servo_state is not None:
                    detail = (
                        f"last SRV_State={last_servo_state.state}, "
                        f"ErrState={int(last_servo_state.error)}"
                    )
                if last_ppk_status is not None:
                    detail += (
                        f", CANALIVE_STATUS={int(last_ppk_status['CANALIVE_STATUS'])}, "
                        f"PPK_OK={int(last_ppk_status['PPK_OK'])}"
                    )
                raise VelocityProfileError(
                    f"SERVO OFF confirmation timed out after {timeout_ms:g} ms ({detail})."
                )

            if now >= next_request_time:
                request = self.encoder.build_servo_state_request()
                self.bus.send(request, timeout=self.send_timeout_seconds)
                self.stats.servo_state_requests += 1
                next_request_time = now + (request_period_ms / 1000.0)
                if self.verbose:
                    payload = " ".join(f"{byte:02X}" for byte in request.data)
                    print(
                        f"[GET_SRV_STATE] ID=0x{request.arbitration_id:03X} "
                        f"data={payload}",
                        flush=True,
                    )

            receive_timeout = max(
                0.0,
                min(deadline, next_request_time) - time.perf_counter(),
            )
            response = self.bus.recv(timeout=receive_timeout)
            if response is None:
                continue

            servo_state = self.encoder.decode_servo_state(response)
            if servo_state is not None:
                last_servo_state = servo_state
                if self.verbose:
                    print(
                        f"[RSP_SRV_STATE] ID=0x{response.arbitration_id:03X} "
                        f"SRV_State={servo_state.state} ErrState={int(servo_state.error)}",
                        flush=True,
                    )
                if servo_state.error:
                    raise VelocityProfileError(
                        "SERVO status reports a latched ErrState=1; "
                        "run ERR CLEAR or reboot before the next profile."
                    )
                if servo_state.state == SERVO_OFF_STATE:
                    self.stats.servo_off_confirmed = True
                    return servo_state
                continue

            ppk_status = self.encoder.decode_ppk_status(response)
            if ppk_status is not None:
                last_ppk_status = ppk_status

    def finish_stats(self) -> TransmissionStats:
        self.stats.schedule_resets = self.scheduler.resets
        self.stats.maximum_lateness_ms = (
            self.scheduler.maximum_lateness_seconds * 1000.0
        )
        return self.stats


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def _node_id(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= 31:
        raise argparse.ArgumentTypeError("must be in the range 1..31")
    return parsed


def _byte_value(value: str) -> int:
    parsed = int(value)
    if not 0 <= parsed <= 255:
        raise argparse.ArgumentTypeError("must be in the range 0..255")
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def _nonnegative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return parsed


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Send a CSV velocity profile to an MSTG motor at a 10 ms interval. "
            "One CSV row is one transmit tick."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("profile", type=Path, help="CSV velocity profile path")
    parser.add_argument(
        "--dbc", type=Path, default=DEFAULT_DBC_PATH, help="MSTG common DBC path"
    )
    parser.add_argument("--node-id", type=_node_id, default=1, help="target motor ID")
    parser.add_argument(
        "--period-ms",
        type=_positive_float,
        default=10.0,
        help="transmit period and CSV sample interval",
    )
    parser.add_argument(
        "--speed-column",
        help="CSV speed column when its header is not a recognized alias",
    )

    can_group = parser.add_argument_group("CAN adapter")
    can_group.add_argument(
        "--interface",
        default="kvaser",
        help=(
            "CAN interface (kvaser, pcan, canable/canable-slcan, slcan, "
            "gs_usb, ...)"
        ),
    )
    can_group.add_argument(
        "--channel",
        help="adapter channel (default: 0, or PCAN_USBBUS1 for pcan)",
    )
    can_group.add_argument("--bitrate", type=_positive_int, default=1_000_000)
    can_group.add_argument(
        "--slcan-baudrate",
        type=_positive_int,
        default=1_000_000,
        help="CANable SLCAN serial-port baud rate",
    )
    can_group.add_argument(
        "--send-timeout-ms",
        type=_nonnegative_float,
        default=20.0,
        help="maximum wait for each CAN adapter send",
    )

    run_group = parser.add_mutually_exclusive_group()
    run_group.add_argument(
        "--repeat", type=_positive_int, default=1, help="number of profile repetitions"
    )
    run_group.add_argument(
        "--loop", action="store_true", help="repeat until Ctrl+C"
    )
    parser.add_argument(
        "--start-alive-count",
        type=_byte_value,
        default=0,
        help="first ALIVE_CNT value",
    )
    parser.add_argument(
        "--cog-mode", action="store_true", help="send COG_MODE=1"
    )
    parser.add_argument(
        "--shutdown-frames",
        "--stop-frames",
        dest="shutdown_frames",
        type=_positive_int,
        default=3,
        help=(
            "CMD_VEL=0, EN=0, ALIVE_MODE=0 frames sent before SERVO OFF "
            "confirmation"
        ),
    )
    parser.add_argument(
        "--servo-off-timeout-ms",
        type=_positive_float,
        default=1000.0,
        help="maximum wait for SRV_State=0 and ErrState=0 after shutdown",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and encode the profile without opening a CAN adapter",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="print every transmitted frame"
    )
    return parser


def _print_configuration(
    profile_path: Path,
    profile: VelocityProfile,
    encoder: VelocityMessageEncoder,
    args: argparse.Namespace,
) -> None:
    mode = "infinite" if args.loop else f"{args.repeat} time(s)"
    print(f"DBC          : {encoder.dbc_path}")
    print(f"Message      : {encoder.message.name}")
    print(f"Motor ID     : {encoder.node_id}")
    print(f"CAN TX ID    : 0x{encoder.arbitration_id:03X} (standard 11-bit)")
    print(f"Profile      : {profile_path.resolve()}")
    print(f"Samples      : {len(profile.speeds_rpm)} ({profile.minimum_rpm}..{profile.maximum_rpm} RPM)")
    print(f"Period       : {args.period_ms:g} ms")
    print(f"Repeat       : {mode}")
    print("ALIVE_MODE   : 0 (fixed)")
    print(f"COG_MODE     : {int(args.cog_mode)}")
    if profile.rounded_value_count:
        print(
            f"Quantization : {profile.rounded_value_count} value(s) rounded to the "
            "DBC's 1 RPM resolution"
        )


def _dry_run(
    profile: VelocityProfile,
    encoder: VelocityMessageEncoder,
    args: argparse.Namespace,
) -> int:
    first_message: can.Message | None = None
    last_message: can.Message | None = None
    alive_counter = args.start_alive_count
    for speed_rpm in profile.speeds_rpm:
        message = encoder.build_message(
            speed_rpm,
            alive_counter,
            cog_mode=args.cog_mode,
        )
        if first_message is None:
            first_message = message
        last_message = message
        alive_counter = (alive_counter + 1) & 0xFF

    assert first_message is not None and last_message is not None
    first_payload = " ".join(f"{byte:02X}" for byte in first_message.data)
    last_payload = " ".join(f"{byte:02X}" for byte in last_message.data)
    shutdown_message = encoder.build_message(
        0,
        alive_counter,
        cog_mode=args.cog_mode,
        enabled=False,
    )
    shutdown_payload = " ".join(f"{byte:02X}" for byte in shutdown_message.data)
    servo_state_request = encoder.build_servo_state_request()
    request_payload = " ".join(f"{byte:02X}" for byte in servo_state_request.data)
    print(f"First payload : {first_payload}")
    print(f"Last payload  : {last_payload}")
    print(f"Shutdown      : {shutdown_payload} (EN=0, ALIVE_MODE=0)")
    print(
        f"State request : ID=0x{servo_state_request.arbitration_id:03X} "
        f"data={request_payload}"
    )
    print(
        f"State response: ID=0x{encoder.servo_state_response_arbitration_id:03X}, "
        "requires SRV_State=0 and ErrState=0"
    )
    print("Dry run passed; no CAN adapter was opened.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    try:
        profile = load_velocity_profile(
            args.profile, period_ms=args.period_ms, speed_column=args.speed_column
        )
        encoder = VelocityMessageEncoder(args.dbc, args.node_id)
        for speed_rpm in profile.speeds_rpm:
            encoder.validate_speed(speed_rpm)
    except VelocityProfileError as exc:
        parser.error(str(exc))

    _print_configuration(args.profile, profile, encoder, args)
    if args.dry_run:
        return _dry_run(profile, encoder, args)

    requested_interface = args.interface.strip().lower()
    interface = normalize_can_interface(requested_interface)
    channel = args.channel if args.channel is not None else default_channel(interface)
    if interface == "slcan" and args.channel is None:
        parser.error(
            "--interface canable/slcan requires a serial port such as --channel COM5"
        )

    bus: can.BusABC | None = None
    transmitter: VelocityProfileTransmitter | None = None
    interrupted = False
    transmit_error: Exception | None = None
    try:
        bus_kwargs = build_bus_kwargs(
            interface=interface,
            channel=channel,
            bitrate=args.bitrate,
            slcan_baudrate=args.slcan_baudrate,
        )
        print(
            f"Opening CAN: interface={requested_interface} (backend={interface}), "
            f"channel={channel}, bitrate={args.bitrate}"
        )
        if interface == "slcan":
            print(f"CANable serial baudrate: {args.slcan_baudrate}")
        bus = can.Bus(**bus_kwargs)
        transmitter = VelocityProfileTransmitter(
            bus,
            encoder,
            period_ms=args.period_ms,
            initial_alive_counter=args.start_alive_count,
            cog_mode=args.cog_mode,
            send_timeout_ms=args.send_timeout_ms,
            verbose=args.verbose,
        )
        transmitter.stream(profile, repeat=args.repeat, loop_forever=args.loop)
    except KeyboardInterrupt:
        interrupted = True
        print("\nCtrl+C received; stopping the motor profile.", file=sys.stderr)
    except (can.CanError, OSError, VelocityProfileError) as exc:
        transmit_error = exc
        print(f"CAN transmission failed: {exc}", file=sys.stderr)
    finally:
        if transmitter is not None and transmitter.profile_send_attempted:
            try:
                transmitter.send_servo_disable(args.shutdown_frames)
                servo_state = transmitter.wait_for_servo_off(
                    timeout_ms=args.servo_off_timeout_ms
                )
                print(
                    "SERVO OFF confirmed: "
                    f"SRV_State={servo_state.state}, ErrState={int(servo_state.error)}."
                )
            except (can.CanError, OSError, VelocityProfileError, KeyboardInterrupt) as exc:
                if transmit_error is None:
                    transmit_error = exc
                print(f"Clean SERVO shutdown failed: {exc}", file=sys.stderr)
        if bus is not None:
            try:
                bus.shutdown()
            except (can.CanError, OSError) as exc:
                if transmit_error is None:
                    transmit_error = exc
                print(f"CAN shutdown failed: {exc}", file=sys.stderr)

    if transmitter is not None:
        stats = transmitter.finish_stats()
        print(
            f"Sent {stats.profile_frames} profile frame(s) and "
            f"{stats.shutdown_frames} shutdown frame(s); "
            f"servo-state requests={stats.servo_state_requests}, "
            f"SERVO OFF confirmed={stats.servo_off_confirmed}."
        )
        print(
            f"Scheduler: max lateness={stats.maximum_lateness_ms:.3f} ms, "
            f"long-stall resets={stats.schedule_resets}."
        )

    if interrupted:
        return 130
    if transmit_error is not None:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
