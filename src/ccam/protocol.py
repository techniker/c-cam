"""Wire protocol of the C-Cam BCi4 USB camera (BCUSB interface board).

Everything in this module is pure: it turns settings into the 16-bit
command words the camera's FPGA understands and decodes raw frame data.
No USB access happens here, which keeps it unit-testable.

USB layer (Cypress FX2 firmware, VID 0x1593 / PID 0x0000):

  0xA4  OUT, no data     pulse FPGA nCONFIG, reset image FIFO
  0xA5  OUT, <=64 bytes  FPGA configuration data (Altera passive serial)
  0xA6  OUT              write boot EEPROM  -- never used by this tool
  0xA7  IN, 64 bytes     read EEPROM page (wIndex = page number)
  0xA8  OUT, n*2 bytes   little-endian 16-bit command words to the FPGA
  0xA9  IN, 8 bytes      status; byte 0 == 1 once the FPGA is configured
  0xAA  OUT, no data     reset image FIFO

Image data arrives on bulk endpoint 0x82.
"""

from __future__ import annotations

import enum
import struct
from dataclasses import dataclass, field, fields

VENDOR_ID = 0x1593
PRODUCT_ID = 0x0000
EP_IMAGE = 0x82

REQ_FPGA_RESET = 0xA4
REQ_FPGA_DATA = 0xA5
REQ_EEPROM_READ = 0xA7
REQ_COMMAND = 0xA8
REQ_STATUS = 0xA9
REQ_FIFO_RESET = 0xAA

RT_OUT = 0x40  # vendor, host-to-device, device recipient
RT_IN = 0xC0  # vendor, device-to-host, device recipient

FPGA_CHUNK = 64
MAX_WORDS_PER_TRANSFER = 32

SENSOR_WIDTH = 1280
SENSOR_HEIGHT = 1024
CLOCK_PER_US = 40  # integration/flash timers count 40 ticks per microsecond
INTEGRATION_MAX_US = 0x6666666  # ~107 s, the vendor limit

# Single-word commands
CMD_START = 0xFF80  # start one frame, no trigger
CMD_START_EXT_TRIGGER = 0xFF81  # arm, frame starts on the external trigger input
CMD_RESET_SM = 0xFFFC  # reset the FPGA state machine (also used to abort)
CMD_ABORT_AUX = 0xFFF6
CMD_SENSOR_RESET = 0xFFFD

# Pixel word layout: 12-bit value plus sync markers in the top bits
PIXEL_MASK = 0x0FFF
FLAG_LINE_START = 0x2000
FLAG_FRAME_START = 0x4000
FLAG_LINE_END = 0x8000


class DataMode(enum.Enum):
    """Pixel format on the wire. Value = code written into register E7.

    The vendor API defines more bit selections (8-bit 7..0, 9..2, 16-bit
    11..2 ...), but the BCi4 USB FPGA logic ignores them: measured on the
    camera, every 16-bit code returns bits 11..0 and every 8-bit code
    returns bits 11..4. Only the two real formats are offered."""

    BITS12 = 0x8  # 16-bit words, sensor bits 11..0
    BITS8 = 0x4  # 8-bit pixels, sensor bits 11..4

    @property
    def bytes_per_pixel(self) -> int:
        return 2 if self.value & 0x8 else 1

    @property
    def bits(self) -> int:
        """Significant bits per pixel value."""
        return 12 if self.value & 0x8 else 8


DATA_MODES = {"12": DataMode.BITS12, "8": DataMode.BITS8}
LEGACY_DATA_MODES = {"10hi": "12", "8lo": "8", "8b1": "8", "8b2": "8", "8b3": "8"}


class TestPattern(enum.IntEnum):
    NONE = 0x00
    DIAG_X = 0x40
    DIAG_Y = 0x60
    DIAG_XOR = 0x70


TEST_PATTERNS = {
    "none": TestPattern.NONE,
    "diag-x": TestPattern.DIAG_X,
    "diag-y": TestPattern.DIAG_Y,
    "diag-xor": TestPattern.DIAG_XOR,
}


class Trigger(enum.Enum):
    SOFTWARE = CMD_START
    EXTERNAL = CMD_START_EXT_TRIGGER


TRIGGERS = {"software": Trigger.SOFTWARE, "external": Trigger.EXTERNAL}

# CC_CAMERA_TRIGGER_SETTINGS flags (register D5)
TRIGGER_INVERT_IN = 0x01
TRIGGER_INVERT_OUT = 0x02
TRIGGER_ARM = 0x04
TRIGGER_ARMED_OUTPUT = 0x08
TRIGGER_EDGE = 0x10
TRIGGER_MASTER_OUTPUT = 0x20

# CTRLBIT register bit numbers
CTRL_SLOW_CALIBRATION = 0
CTRL_FLASH = 1
CTRL_UNITY_GAIN = 2
CTRL_LINE_SCAN = 6
CTRL_SINGLE_SHOT = 7


def _check(name: str, value: int, lo: int, hi: int) -> int:
    value = int(value)
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be in {lo}..{hi}, got {value}")
    return value


# --- individual register encoders -------------------------------------------


def integration_time(us: int) -> list[int]:
    n = _check("exposure_us", us, 1, INTEGRATION_MAX_US) * CLOCK_PER_US
    return [
        0xE300 | (n >> 24) & 0xFF,
        0xE200 | (n >> 16) & 0xFF,
        0xE100 | (n >> 8) & 0xFF,
        0xE000 | n & 0xFF,
    ]


def gain(value: int) -> list[int]:
    return [0xE400 | _check("gain", value, 0, 15)]


def offset(value: int) -> list[int]:
    return [0xEA00 | _check("offset", value, 0, 255)]


def precharge(value: int) -> list[int]:
    v = _check("precharge", value, 0, 255)
    return [0xE800 | v, 0xE900 | v]


def anaval3(value: int) -> list[int]:
    return [0xEB00 | _check("anaval3", value, 0, 255)]


def mode_register(data_mode: DataMode, pattern: TestPattern) -> list[int]:
    """Register E7: bits 3..0 data mode, bits 6..4 test pattern."""
    return [0xE700 | int(pattern) | data_mode.value]


def ctrl_bit(bit: int, on: bool) -> list[int]:
    return [0xFFC0 | (_check("ctrl bit", bit, 0, 7) << 1) | int(bool(on))]


def nlist_ops(value: int) -> list[int]:
    return [0xFA00 | _check("nlist_ops", value, 0, 255)]


def trigger_settings(flags: int) -> list[int]:
    return [0xD500 | _check("trigger flags", flags, 0, 255)]


def _timer24(select: int, name: str, us: int) -> list[int]:
    n = _check(name, us, 0, 0xFFFFFF // CLOCK_PER_US) * CLOCK_PER_US
    return [select, 0xFE00 | n & 0xFF, 0xFE00 | (n >> 8) & 0xFF, 0xFE00 | (n >> 16) & 0xFF]


def flash_delay(us: int) -> list[int]:
    return _timer24(0xFC04, "flash_delay_us", us)


def flash_width(us: int) -> list[int]:
    return _timer24(0xFC08, "flash_width_us", us)


@dataclass(frozen=True)
class Window:
    """Window of interest, inclusive pixel coordinates."""

    x0: int = 0
    y0: int = 0
    x1: int = SENSOR_WIDTH - 1
    y1: int = SENSOR_HEIGHT - 1

    @classmethod
    def from_xywh(cls, x: int, y: int, w: int, h: int) -> "Window":
        return cls(x, y, x + w - 1, y + h - 1)

    def __post_init__(self) -> None:
        if not (0 <= self.x0 <= self.x1 < SENSOR_WIDTH):
            raise ValueError(f"x range {self.x0}..{self.x1} outside 0..{SENSOR_WIDTH - 1}")
        if not (0 <= self.y0 <= self.y1 < SENSOR_HEIGHT):
            raise ValueError(f"y range {self.y0}..{self.y1} outside 0..{SENSOR_HEIGHT - 1}")
        if self.width * self.height < 4:
            raise ValueError("window must contain at least 4 pixels")

    @property
    def width(self) -> int:
        return self.x1 - self.x0 + 1

    @property
    def height(self) -> int:
        return self.y1 - self.y0 + 1

    def words(self) -> list[int]:
        return [
            0x8000 | self.y0,
            0x9000 | self.y1,
            0xA000 | self.x0,
            0xB000 | self.x1,
            0xC001,  # y increment (not used by the BCi4, must be 1)
            0xD001,  # x increment
        ]


@dataclass
class Settings:
    """Complete camera configuration. The camera cannot report its settings
    back, so the full set is always sent before capturing."""

    exposure_us: int = 15000
    gain: int = 0
    offset: int = 150
    precharge: int = 48
    anaval3: int = 200
    data_mode: str = "12"
    test_pattern: str = "none"
    window: Window = field(default_factory=Window)
    trigger: str = "software"
    trigger_flags: int = TRIGGER_EDGE
    flash_delay_us: int = 0
    flash_width_us: int = 0
    unity_gain: bool = False
    slow_calibration: bool = False
    flash: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if self.data_mode not in DATA_MODES:
            raise ValueError(f"data_mode must be one of {', '.join(DATA_MODES)}")
        if self.test_pattern not in TEST_PATTERNS:
            raise ValueError(f"test_pattern must be one of {', '.join(TEST_PATTERNS)}")
        if self.trigger not in TRIGGERS:
            raise ValueError(f"trigger must be one of {', '.join(TRIGGERS)}")
        # run every encoder once so range errors surface early
        self.command_groups()

    @property
    def mode(self) -> DataMode:
        return DATA_MODES[self.data_mode]

    @property
    def frame_bytes(self) -> int:
        return self.window.width * self.window.height * self.mode.bytes_per_pixel

    def command_groups(self) -> list[list[int]]:
        """Word groups in the order the vendor software sends them.
        Each group goes out as one 0xA8 transfer."""
        mode = mode_register(self.mode, TEST_PATTERNS[self.test_pattern])
        return [
            [CMD_RESET_SM],
            mode,
            gain(self.gain),
            ctrl_bit(CTRL_SINGLE_SHOT, True),
            ctrl_bit(CTRL_UNITY_GAIN, self.unity_gain),
            ctrl_bit(CTRL_SLOW_CALIBRATION, self.slow_calibration),
            ctrl_bit(CTRL_FLASH, self.flash),
            anaval3(self.anaval3),
            precharge(self.precharge),
            integration_time(self.exposure_us),
            offset(self.offset),
            nlist_ops(1),
            self.window.words(),
            flash_delay(self.flash_delay_us),
            flash_width(self.flash_width_us),
            trigger_settings(self.trigger_flags),
        ]

    def to_dict(self) -> dict:
        d = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "window"}
        w = self.window
        d["window"] = [w.x0, w.y0, w.width, w.height]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        d = dict(d)
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        if "window" in d:
            d["window"] = Window.from_xywh(*d["window"])
        if "data_mode" in d:  # names used by earlier versions
            d["data_mode"] = LEGACY_DATA_MODES.get(str(d["data_mode"]), str(d["data_mode"]))
        return cls(**d)


def pack_words(words: list[int]) -> bytes:
    return struct.pack(f"<{len(words)}H", *words)


def fpga_chunks(bitstream: bytes) -> list[bytes]:
    """Split an Altera .ttb/.rbf file into 0xA5 payloads. The vendor driver
    resends the first chunk at the end to give the FPGA extra clocks."""
    if not bitstream:
        raise ValueError("empty FPGA logic file")
    chunks = [bitstream[i : i + FPGA_CHUNK] for i in range(0, len(bitstream), FPGA_CHUNK)]
    return chunks + [bitstream[:FPGA_CHUNK]]
