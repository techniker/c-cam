"""USB access to the C-Cam BCi4 camera via libusb-1.0 (pyusb)."""

from __future__ import annotations

import ctypes.util
import glob
import os
import struct
import time
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import numpy as np
import usb.backend.libusb1
import usb.core
import usb.util

from . import protocol as P

DEFAULT_LOGIC = "bci4-3u20nf.ttb"


class CameraError(RuntimeError):
    pass


class Cancelled(Exception):
    """A frame read was interrupted through its cancel callback."""


def _backend():
    """Find libusb-1.0, including Homebrew/MacPorts locations that the
    default ctypes search on macOS does not cover."""
    candidates = [os.environ.get("CCAM_LIBUSB")]
    candidates.append(ctypes.util.find_library("usb-1.0"))
    for pattern in (
        "/opt/homebrew/lib/libusb-1.0*.dylib",
        "/usr/local/lib/libusb-1.0*.dylib",
        "/opt/local/lib/libusb-1.0*.dylib",
    ):
        candidates.extend(sorted(glob.glob(pattern)))
    for path in candidates:
        if not path:
            continue
        be = usb.backend.libusb1.get_backend(find_library=lambda _n, p=path: p)
        if be is not None:
            return be
    raise CameraError(
        "libusb-1.0 not found. Install it (macOS: 'brew install libusb', "
        "Debian/Ubuntu: 'sudo apt install libusb-1.0-0') or set CCAM_LIBUSB."
    )


def logic_path(name_or_path: str | None = None) -> Path:
    """Resolve an FPGA logic file: an explicit path, or a file bundled
    with the package."""
    name = name_or_path or DEFAULT_LOGIC
    p = Path(name).expanduser()
    if p.is_file():
        return p
    bundled = resources.files("ccam") / "logic" / name
    if bundled.is_file():
        return Path(str(bundled))
    raise CameraError(f"FPGA logic file not found: {name}")


def bundled_logic() -> list[str]:
    return sorted(p.name for p in (resources.files("ccam") / "logic").iterdir() if p.name.endswith(".ttb"))


@dataclass
class DeviceInfo:
    bus: int
    address: int
    manufacturer: str
    product: str
    serial: str
    camera_number: int | None
    fpga_configured: bool


def find_devices() -> list[usb.core.Device]:
    return list(usb.core.find(find_all=True, idVendor=P.VENDOR_ID, idProduct=P.PRODUCT_ID, backend=_backend()))


class Camera:
    """One BCi4 camera.

    >>> with Camera() as cam:
    ...     cam.ensure_configured()
    ...     img = cam.grab(Settings(exposure_us=10000))
    """

    def __init__(self, index: int = 0, serial: str | None = None):
        devs = find_devices()
        if serial is not None:
            devs = [d for d in devs if _string(d, d.iSerialNumber) == serial]
        if not devs:
            raise CameraError(
                "no C-Cam BCi4 camera (USB 1593:0000) found"
                + ("" if serial is None else f" with serial {serial!r}")
            )
        if index >= len(devs):
            raise CameraError(f"camera index {index} requested, only {len(devs)} found")
        self.dev = devs[index]
        try:
            self.dev.set_configuration(1)
        except usb.core.USBError as e:
            if e.errno == 16:  # busy: already configured, e.g. by an earlier run
                pass
            elif e.errno == 13:
                raise CameraError(
                    "permission denied opening the camera. On Linux install "
                    "udev/99-ccam.rules (see README) or run with sudo."
                ) from e
            else:
                raise
        usb.util.claim_interface(self.dev, 0)

    # --- context management -------------------------------------------------

    def close(self) -> None:
        if self.dev is not None:
            usb.util.release_interface(self.dev, 0)
            usb.util.dispose_resources(self.dev)
            self.dev = None

    def __enter__(self) -> "Camera":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- low level ------------------------------------------------------------

    def _out(self, request: int, data: bytes | None = None, timeout: int = 1000) -> None:
        self.dev.ctrl_transfer(P.RT_OUT, request, 0, 0, data, timeout=timeout)

    def _in(self, request: int, length: int, index: int = 0, timeout: int = 1000) -> bytes:
        return bytes(self.dev.ctrl_transfer(P.RT_IN, request, 0, index, length, timeout=timeout))

    def send_words(self, words: list[int]) -> None:
        for i in range(0, len(words), P.MAX_WORDS_PER_TRANSFER):
            self._out(P.REQ_COMMAND, P.pack_words(words[i : i + P.MAX_WORDS_PER_TRANSFER]))

    def status(self) -> bytes:
        return self._in(P.REQ_STATUS, 8)

    @property
    def fpga_configured(self) -> bool:
        return self.status()[0] == 1

    def read_eeprom(self, page: int) -> bytes:
        """Read one 64-byte EEPROM page (read-only; this tool never writes it)."""
        return self._in(P.REQ_EEPROM_READ, 64, index=page)

    def dump_eeprom(self, size: int = 8192) -> bytes:
        return b"".join(self.read_eeprom(p) for p in range(size // 64))

    @property
    def camera_number(self) -> int | None:
        try:
            return struct.unpack("<I", self.read_eeprom(0x40)[:4])[0]
        except usb.core.USBError:
            return None

    def info(self) -> DeviceInfo:
        d = self.dev
        return DeviceInfo(
            bus=d.bus,
            address=d.address,
            manufacturer=_string(d, d.iManufacturer),
            product=_string(d, d.iProduct),
            serial=_string(d, d.iSerialNumber),
            camera_number=self.camera_number,
            fpga_configured=self.fpga_configured,
        )

    def reset_fifo(self) -> None:
        self._out(P.REQ_FIFO_RESET)

    def abort(self) -> None:
        """Stop a running acquisition and flush stale image data."""
        self.send_words([P.CMD_RESET_SM])
        self.reset_fifo()
        try:
            self.dev.clear_halt(P.EP_IMAGE)
        except usb.core.USBError:
            pass

    # --- FPGA ---------------------------------------------------------------

    def load_logic(self, logic: str | None = None, progress=None) -> float:
        """Upload FPGA logic. Required after every power-up. Returns seconds taken."""
        data = logic_path(logic).read_bytes()
        chunks = P.fpga_chunks(data)
        t0 = time.monotonic()
        self._out(P.REQ_FPGA_RESET, timeout=10000)
        time.sleep(0.5)
        for i, chunk in enumerate(chunks):
            self._out(P.REQ_FPGA_DATA, chunk, timeout=500)
            if progress and i % 64 == 0:
                progress(i, len(chunks))
        if progress:
            progress(len(chunks), len(chunks))
        time.sleep(0.05)
        self.reset_fifo()
        time.sleep(0.1)
        if not self.fpga_configured:
            raise CameraError("FPGA did not report configuration done after upload")
        return time.monotonic() - t0

    def ensure_configured(self, logic: str | None = None, progress=None) -> bool:
        """Load the FPGA logic if needed. Returns True if it was loaded."""
        if self.fpga_configured:
            return False
        self.load_logic(logic, progress)
        return True

    # --- acquisition ------------------------------------------------------------

    def configure(self, settings: P.Settings) -> None:
        for group in settings.command_groups():
            self.send_words(group)

    def read_frame_raw(
        self,
        settings: P.Settings,
        timeout_ms: int | None = None,
        cancel=None,
    ) -> bytes:
        """Read one frame. timeout_ms=0 waits forever. `cancel` is an optional
        callable polled about every 200 ms; returning True raises Cancelled."""
        size = settings.frame_bytes
        if timeout_ms is None:
            timeout_ms = settings.exposure_us // 1000 + 2000
        buf = bytearray()
        deadline = None if timeout_ms == 0 else time.monotonic() + timeout_ms / 1000
        while len(buf) < size:
            if cancel is not None and cancel():
                raise Cancelled()
            left = 200 if deadline is None else int((deadline - time.monotonic()) * 1000)
            if left <= 0:
                raise CameraError(
                    f"timeout after {timeout_ms} ms: got {len(buf)} of {size} bytes"
                    + (" (waiting for external trigger?)" if settings.trigger == "external" else "")
                )
            step = min(left, 200) if cancel is not None else left
            try:
                buf += self.dev.read(P.EP_IMAGE, size - len(buf), timeout=max(step, 1))
            except usb.core.USBTimeoutError:
                continue
        return bytes(buf)

    def grab(
        self,
        settings: P.Settings,
        count: int = 1,
        configure: bool = True,
        timeout_ms: int | None = None,
        keep_flags: bool = False,
        cancel=None,
        settle: bool = True,
    ):
        """Capture `count` frames. Yields numpy arrays (uint16 or uint8).

        The first frame after a configuration change can contain a stale
        last row, so with settle=True (software trigger only) one frame is
        captured and dropped after configuring."""
        if configure:
            self.reset_fifo()
            self.configure(settings)
        start = P.TRIGGERS[settings.trigger].value
        drop = 1 if configure and settle and settings.trigger == "software" else 0
        for i in range(count + drop):
            self.send_words([start])
            try:
                raw = self.read_frame_raw(settings, timeout_ms, cancel)
            except BaseException:
                self.abort()
                raise
            if i >= drop:
                yield decode_frame(raw, settings, keep_flags=keep_flags)


def decode_frame(raw: bytes, settings: P.Settings, keep_flags: bool = False) -> np.ndarray:
    w, h = settings.window.width, settings.window.height
    if settings.mode.bytes_per_pixel == 1:
        return np.frombuffer(raw, dtype=np.uint8).reshape(h, w).copy()
    a = np.frombuffer(raw, dtype="<u2").reshape(h, w)
    if keep_flags:
        return a.astype(np.uint16)
    if settings.test_pattern == "none" and not (a[0, 0] & P.FLAG_FRAME_START):
        raise CameraError("frame out of sync (no frame-start marker); try 'ccam reset'")
    return (a & P.PIXEL_MASK).astype(np.uint16)


def _string(dev, idx) -> str:
    try:
        return usb.util.get_string(dev, idx) or ""
    except (usb.core.USBError, ValueError):
        return ""
