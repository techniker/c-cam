import json

import numpy as np
import pytest

from ccam import protocol as P
from ccam.cli import apply_overrides, parse_time_us
from ccam.device import decode_frame


# Reference words recorded from the vendor sample sequence for "BCi4 USB3"
def test_integration_time_15ms():
    assert P.integration_time(15000) == [0xE300, 0xE209, 0xE127, 0xE0C0]


def test_simple_registers():
    assert P.gain(0) == [0xE400]
    assert P.anaval3(200) == [0xEBC8]
    assert P.precharge(48) == [0xE830, 0xE930]
    assert P.offset(150) == [0xEA96]
    assert P.nlist_ops(1) == [0xFA01]
    assert P.trigger_settings(0x10) == [0xD510]


def test_ctrl_bit_single_shot():
    # CC_SetParameter(CTRLBIT, 0x701) -> FFCF
    assert P.ctrl_bit(7, True) == [0xFFCF]
    assert P.ctrl_bit(2, False) == [0xFFC4]


def test_mode_register():
    assert P.mode_register(P.DataMode.BITS12, P.TestPattern.NONE) == [0xE708]
    assert P.mode_register(P.DataMode.BITS12, P.TestPattern.DIAG_X) == [0xE748]
    assert P.mode_register(P.DataMode.BITS8, P.TestPattern.NONE) == [0xE704]


def test_flash_timers():
    assert P.flash_delay(200) == [0xFC04, 0xFE40, 0xFE1F, 0xFE00]
    assert P.flash_width(1200) == [0xFC08, 0xFE80, 0xFEBB, 0xFE00]


def test_full_window():
    assert P.Window().words() == [0x8000, 0x93FF, 0xA000, 0xB4FF, 0xC001, 0xD001]


def test_window_xywh_and_bounds():
    w = P.Window.from_xywh(100, 200, 640, 480)
    assert (w.x1, w.y1, w.width, w.height) == (739, 679, 640, 480)
    with pytest.raises(ValueError):
        P.Window.from_xywh(1000, 0, 400, 10)


@pytest.mark.parametrize("field,value", [("gain", 16), ("offset", 256), ("exposure_us", 0)])
def test_range_checks(field, value):
    with pytest.raises(ValueError):
        P.Settings(**{field: value})


def test_frame_bytes():
    assert P.Settings().frame_bytes == 1280 * 1024 * 2
    assert P.Settings(data_mode="8").frame_bytes == 1280 * 1024


def test_fpga_chunks_resend_first():
    data = bytes(range(256)) * 3  # 768 bytes
    chunks = P.fpga_chunks(data)
    assert len(chunks) == 13 and chunks[-1] == data[:64]
    assert b"".join(chunks[:-1]) == data


def test_settings_roundtrip():
    s = P.Settings(exposure_us=1234, gain=3, window=P.Window.from_xywh(10, 20, 30, 40))
    assert P.Settings.from_dict(json.loads(json.dumps(s.to_dict()))) == s


def test_overrides():
    s = apply_overrides(P.Settings(), ["exposure=2.5ms", "gain=4", "roi=0,0,640,512", "unity_gain=on"])
    assert (s.exposure_us, s.gain, s.window.width, s.unity_gain) == (2500, 4, 640, True)
    with pytest.raises(ValueError):
        apply_overrides(P.Settings(), ["bogus=1"])


def test_parse_time():
    assert parse_time_us("1s") == 1_000_000
    assert parse_time_us("200us") == 200
    assert parse_time_us("15000") == 15000


def test_decode_strips_markers():
    s = P.Settings(window=P.Window.from_xywh(0, 0, 4, 2))
    words = np.array([[0x6123, 5, 6, 0x8007], [0x2008, 9, 10, 0x8FFF]], "<u2")
    img = decode_frame(words.tobytes(), s)
    assert img.tolist() == [[0x123, 5, 6, 7], [8, 9, 10, 0xFFF]]


def test_decode_detects_desync():
    s = P.Settings(window=P.Window.from_xywh(0, 0, 2, 2))
    with pytest.raises(Exception):
        decode_frame(np.array([[5, 6], [7, 8]], "<u2").tobytes(), s)


def test_window_minimum_size():
    with pytest.raises(ValueError):
        P.Window.from_xywh(0, 0, 1, 1)


def test_only_real_data_modes_and_legacy_names():
    assert set(P.DATA_MODES) == {"12", "8"}
    assert P.Settings.from_dict({"data_mode": "10hi"}).data_mode == "12"
    assert P.Settings.from_dict({"data_mode": "8lo"}).data_mode == "8"
