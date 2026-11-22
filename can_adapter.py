from __future__ import annotations

import sys
from typing import Any


CANABLE_SLCAN_USB_IDS = {
    (0x16D0, 0x117E),  # CANable 2 / MKS CANable V2.0 stock SLCAN firmware
    (0x0483, 0x5740),  # STM32 virtual COM port used by some SLCAN builds
}

CAN_DEVICE_OPTIONS = (
    ("Kvaser", "kvaser"),
    ("PCAN", "pcan"),
    ("CANable V2 Pro (SLCAN)", "slcan"),
    ("CANable V2 Pro (candleLight)", "gs_usb"),
)


def build_bus_kwargs(
    *,
    interface: str,
    channel: str | int,
    bitrate: int,
    slcan_baudrate: int = 1_000_000,
) -> dict[str, Any]:
    """Build backend-specific arguments accepted by python-can."""
    backend = interface.strip().lower()
    normalized_channel: str | int = channel
    if backend == "slcan":
        normalized_channel = str(channel).strip()
        # The keyword changed from ttyBaudrate to tty_baudrate in python-can
        # 4.5. The documented channel suffix works with both old and new APIs.
        if "@" not in normalized_channel:
            normalized_channel = f"{normalized_channel}@{slcan_baudrate}"
    elif isinstance(channel, str) and channel.strip().isdigit():
        normalized_channel = int(channel.strip())

    kwargs: dict[str, Any] = {
        "interface": backend,
        "channel": normalized_channel,
        "bitrate": bitrate,
    }
    return kwargs


def serial_port_placeholder() -> str:
    """Example SLCAN channel for this OS (Windows COM port, macOS/Linux tty)."""
    if sys.platform == "win32":
        return "COM port, e.g. COM6"
    if sys.platform == "darwin":
        return "serial port, e.g. /dev/cu.usbmodem…"
    return "serial port, e.g. /dev/ttyACM0"


def default_channel(interface: str) -> str:
    if interface == "pcan":
        return "PCAN_USBBUS1"
    return "0"


def detect_canable_slcan_channels() -> list[str]:
    """Return serial ports that look like a CANable running SLCAN firmware."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []

    matches: list[str] = []
    for port in list_ports.comports():
        vid_pid = (getattr(port, "vid", None), getattr(port, "pid", None))
        description = " ".join(
            str(value or "")
            for value in (
                getattr(port, "description", None),
                getattr(port, "manufacturer", None),
                getattr(port, "product", None),
                getattr(port, "hwid", None),
            )
        ).lower()
        if vid_pid in CANABLE_SLCAN_USB_IDS or "canable" in description:
            device = str(getattr(port, "device", "")).strip()
            if device and device not in matches:
                matches.append(device)
    return matches
