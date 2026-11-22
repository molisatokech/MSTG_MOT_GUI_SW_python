from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import can

from velocity_profile_cli import (
    DEFAULT_DBC_PATH,
    VelocityMessageEncoder,
    VelocityProfile,
    VelocityProfileError,
    VelocityProfileTransmitter,
    load_velocity_profile,
    main,
    normalize_can_interface,
)


def build_servo_state_response(
    encoder: VelocityMessageEncoder,
    *,
    state: int = 0,
    error: bool = False,
) -> can.Message:
    values = {
        signal.name: 0 for signal in encoder.servo_state_response_message.signals
    }
    values.update({"SRV_State": state, "ErrState": int(error)})
    payload = encoder.servo_state_response_message.encode(values)
    return can.Message(
        arbitration_id=encoder.servo_state_response_arbitration_id,
        data=payload,
        is_extended_id=False,
    )


class FakeServoBus:
    def __init__(
        self,
        encoder: VelocityMessageEncoder,
        *,
        fail_send_call: int | None = None,
        interrupt_send_call: int | None = None,
        servo_state: int = 0,
        servo_error: bool = False,
        respond: bool = True,
    ) -> None:
        self.encoder = encoder
        self.fail_send_call = fail_send_call
        self.interrupt_send_call = interrupt_send_call
        self.servo_state = servo_state
        self.servo_error = servo_error
        self.respond = respond
        self.calls: list[can.Message] = []
        self.responses: list[can.Message] = []
        self.shutdown_called = False

    def send(self, message: can.Message, timeout=None) -> None:
        self.calls.append(message)
        call_number = len(self.calls)
        if call_number == self.interrupt_send_call:
            raise KeyboardInterrupt
        if call_number == self.fail_send_call:
            raise can.CanError("injected send failure")
        if (
            self.respond
            and message.arbitration_id
            == self.encoder.function_request_arbitration_id
        ):
            self.responses.append(
                build_servo_state_response(
                    self.encoder,
                    state=self.servo_state,
                    error=self.servo_error,
                )
            )

    def recv(self, timeout=None):
        if self.responses:
            return self.responses.pop(0)
        return None

    def shutdown(self) -> None:
        self.shutdown_called = True


def run_main_silently(arguments: list[str], fake_bus: FakeServoBus) -> int:
    with (
        patch("velocity_profile_cli.can.Bus", return_value=fake_bus),
        redirect_stdout(io.StringIO()),
        redirect_stderr(io.StringIO()),
    ):
        return main(arguments)


class LoadVelocityProfileTests(unittest.TestCase):
    def _write_csv(self, text: str) -> Path:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        path = Path(temporary_directory.name) / "profile.csv"
        path.write_text(text, encoding="utf-8")
        return path

    def test_loads_timed_profile_and_rounds_to_dbc_resolution(self) -> None:
        profile = load_velocity_profile(
            self._write_csv(
                "time_ms,speed_rpm\n"
                "0,0\n"
                "10,100.4\n"
                "20,100.5\n"
                "30,-100.5\n"
            )
        )

        self.assertEqual(profile.speeds_rpm, (0, 100, 101, -101))
        self.assertEqual(profile.rounded_value_count, 3)

    def test_loads_headerless_single_column_profile(self) -> None:
        profile = load_velocity_profile(self._write_csv("0\n100\n-100\n"))

        self.assertEqual(profile.speeds_rpm, (0, 100, -100))

    def test_rejects_timestamp_that_is_not_on_10_ms_grid(self) -> None:
        path = self._write_csv("time_ms,speed_rpm\n0,0\n11,100\n")

        with self.assertRaisesRegex(VelocityProfileError, "advance by 10 ms"):
            load_velocity_profile(path)


class VelocityMessageEncoderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)

    def test_default_profile_frame_has_alive_mode_disabled(self) -> None:
        message = self.encoder.build_message(-100, alive_counter=7)

        self.assertEqual(message.arbitration_id, 0x041)
        self.assertFalse(message.is_extended_id)
        self.assertEqual(bytes(message.data), bytes.fromhex("9C FF 07 00 00 00 00 80"))

    def test_clean_shutdown_frame_disables_servo_and_alive_monitor(self) -> None:
        message = self.encoder.build_message(
            0, alive_counter=8, enabled=False
        )
        decoded = self.encoder.message.decode(message.data, decode_choices=False)

        self.assertEqual(bytes(message.data), bytes.fromhex("00 00 08 00 00 00 00 00"))
        self.assertEqual(decoded["CMD_VEL"], 0)
        self.assertEqual(decoded["EN"], 0)
        self.assertEqual(decoded["ALIVE_MODE"], 0)

    def test_servo_state_request_and_response_use_node_one_ids(self) -> None:
        request = self.encoder.build_servo_state_request()
        response = build_servo_state_response(self.encoder)
        decoded = self.encoder.decode_servo_state(response)

        self.assertEqual(request.arbitration_id, 0x044)
        self.assertEqual(bytes(request.data), bytes.fromhex("00 40 00 00 00 00 00 00"))
        self.assertEqual(response.arbitration_id, 0x053)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.state, 0)
        self.assertFalse(decoded.error)

    def test_rejects_velocity_outside_dbc_range(self) -> None:
        with self.assertRaisesRegex(VelocityProfileError, "above the DBC maximum"):
            self.encoder.build_message(32768, alive_counter=0)


class TransmissionLifecycleTests(unittest.TestCase):
    def _write_profile(self, values: str) -> Path:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        path = Path(temporary_directory.name) / "profile.csv"
        path.write_text("speed_rpm\n" + values, encoding="utf-8")
        return path

    def _main_arguments(self, profile_path: Path) -> list[str]:
        return [
            str(profile_path),
            "--interface",
            "virtual",
            "--period-ms",
            "0.001",
            "--servo-off-timeout-ms",
            "10",
        ]

    def _assert_clean_shutdown_frames(
        self,
        encoder: VelocityMessageEncoder,
        calls: list[can.Message],
    ) -> None:
        shutdown_calls = calls[-4:-1]
        self.assertEqual(len(shutdown_calls), 3)
        for call in shutdown_calls:
            decoded = encoder.message.decode(call.data, decode_choices=False)
            self.assertEqual(decoded["CMD_VEL"], 0)
            self.assertEqual(decoded["EN"], 0)
            self.assertEqual(decoded["ALIVE_MODE"], 0)
        self.assertEqual(
            calls[-1].arbitration_id, encoder.function_request_arbitration_id
        )

    def test_normal_completion_disables_and_confirms_servo_off(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder)

        exit_code = run_main_silently(
            self._main_arguments(self._write_profile("100\n")), fake_bus
        )

        self.assertEqual(exit_code, 0)
        self.assertTrue(fake_bus.shutdown_called)
        self.assertEqual(len(fake_bus.calls), 5)
        profile = encoder.message.decode(fake_bus.calls[0].data, decode_choices=False)
        self.assertEqual(profile["ALIVE_MODE"], 0)
        self.assertEqual(profile["EN"], 1)
        self._assert_clean_shutdown_frames(encoder, fake_bus.calls)

    def test_first_send_failure_still_attempts_clean_shutdown(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder, fail_send_call=1)

        exit_code = run_main_silently(
            self._main_arguments(self._write_profile("100\n")), fake_bus
        )

        self.assertEqual(exit_code, 1)
        self.assertTrue(fake_bus.shutdown_called)
        self.assertEqual(len(fake_bus.calls), 5)
        self._assert_clean_shutdown_frames(encoder, fake_bus.calls)

    def test_ctrl_c_after_profile_frame_attempts_clean_shutdown(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder, interrupt_send_call=2)

        exit_code = run_main_silently(
            self._main_arguments(self._write_profile("100\n200\n")), fake_bus
        )

        self.assertEqual(exit_code, 130)
        self.assertTrue(fake_bus.shutdown_called)
        self.assertEqual(len(fake_bus.calls), 6)
        self._assert_clean_shutdown_frames(encoder, fake_bus.calls)

    def test_latched_error_response_makes_shutdown_fail(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder, servo_error=True)

        exit_code = run_main_silently(
            self._main_arguments(self._write_profile("100\n")), fake_bus
        )

        self.assertEqual(exit_code, 1)
        self.assertTrue(fake_bus.shutdown_called)

    def test_missing_servo_state_response_times_out_and_closes_bus(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder, respond=False)
        arguments = self._main_arguments(self._write_profile("100\n"))
        timeout_index = arguments.index("--servo-off-timeout-ms") + 1
        arguments[timeout_index] = "1"

        exit_code = run_main_silently(arguments, fake_bus)

        self.assertEqual(exit_code, 1)
        self.assertTrue(fake_bus.shutdown_called)
        self.assertGreaterEqual(
            sum(
                call.arbitration_id == encoder.function_request_arbitration_id
                for call in fake_bus.calls
            ),
            1,
        )

    def test_alive_counter_wraps_across_repeat_and_shutdown_boundary(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder)
        transmitter = VelocityProfileTransmitter(
            fake_bus,
            encoder,
            period_ms=0.001,
            initial_alive_counter=254,
        )

        transmitter.stream(VelocityProfile((10, 20)), repeat=2)
        transmitter.send_servo_disable(1)

        decoded = [
            encoder.message.decode(call.data, decode_choices=False)
            for call in fake_bus.calls
        ]
        self.assertEqual(
            [frame["CMD_VEL"] for frame in decoded], [10, 20, 10, 20, 0]
        )
        self.assertEqual(
            [frame["ALIVE_CNT"] for frame in decoded], [254, 255, 0, 1, 2]
        )
        self.assertEqual(decoded[-1]["EN"], 0)
        self.assertEqual(decoded[-1]["ALIVE_MODE"], 0)


class CanInterfaceTests(unittest.TestCase):
    def test_canable_names_map_to_python_can_slcan_backend(self) -> None:
        self.assertEqual(normalize_can_interface("CANable"), "slcan")
        self.assertEqual(normalize_can_interface("canable-slcan"), "slcan")
        self.assertEqual(normalize_can_interface("slcan"), "slcan")

    def test_canable_defaults_use_one_mbps_can_and_serial_rates(self) -> None:
        encoder = VelocityMessageEncoder(DEFAULT_DBC_PATH, node_id=1)
        fake_bus = FakeServoBus(encoder)
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        profile_path = Path(temporary_directory.name) / "profile.csv"
        profile_path.write_text("speed_rpm\n0\n", encoding="utf-8")

        with (
            patch("velocity_profile_cli.can.Bus", return_value=fake_bus) as bus_factory,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            exit_code = main(
                [
                    str(profile_path),
                    "--interface",
                    "canable",
                    "--channel",
                    "COM5",
                    "--period-ms",
                    "0.001",
                    "--servo-off-timeout-ms",
                    "10",
                ]
            )

        self.assertEqual(exit_code, 0)
        bus_factory.assert_called_once_with(
            interface="slcan",
            channel="COM5@1000000",
            bitrate=1_000_000,
        )
        self.assertEqual(len(fake_bus.calls), 5)


if __name__ == "__main__":
    unittest.main()
