"""ccam - configure and read out C-Cam BCi4 USB cameras."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import fields
from pathlib import Path

from . import __version__
from . import protocol as P
from .device import Camera, CameraError, bundled_logic, find_devices, logic_path
from .imageio import FORMATS, preview, save, stats

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ccam"
DEFAULT_PROFILE = CONFIG_DIR / "settings.json"

BOOL_KEYS = {f.name for f in fields(P.Settings) if f.type in ("bool", bool)}
INT_KEYS = {f.name for f in fields(P.Settings) if f.type in ("int", int)}


# --- profile handling --------------------------------------------------------


def load_profile(path: Path) -> P.Settings:
    if path.is_file():
        return P.Settings.from_dict(json.loads(path.read_text()))
    return P.Settings()


def save_profile(path: Path, s: P.Settings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(s.to_dict(), indent=2) + "\n")


def parse_assignment(text: str) -> tuple[str, object]:
    if "=" not in text:
        raise ValueError(f"expected key=value, got {text!r}")
    key, value = (t.strip() for t in text.split("=", 1))
    key = key.replace("-", "_")
    aliases = {"exposure": "exposure_us", "exp": "exposure_us", "roi": "window", "mode": "data_mode", "pattern": "test_pattern"}
    key = aliases.get(key, key)
    if key == "window":
        if value in ("full", "max"):
            return key, [0, 0, P.SENSOR_WIDTH, P.SENSOR_HEIGHT]
        parts = [int(v, 0) for v in value.replace("x", ",").split(",")]
        if len(parts) != 4:
            raise ValueError("window must be x,y,width,height or 'full'")
        return key, parts
    if key == "exposure_us":
        return key, parse_time_us(value)
    if key in ("flash_delay_us", "flash_width_us"):
        return key, parse_time_us(value)
    if key in BOOL_KEYS:
        return key, value.lower() in ("1", "on", "true", "yes")
    if key in INT_KEYS:
        return key, int(value, 0)
    return key, value


def parse_time_us(text: str) -> int:
    """'15000', '15ms', '0.5s', '200us' -> microseconds."""
    t = text.strip().lower()
    for suffix, mult in (("us", 1), ("µs", 1), ("ms", 1000), ("s", 1_000_000)):
        if t.endswith(suffix):
            return round(float(t[: -len(suffix)]) * mult)
    return int(t, 0)


def apply_overrides(s: P.Settings, assignments: list[str]) -> P.Settings:
    d = s.to_dict()
    for a in assignments:
        k, v = parse_assignment(a)
        d[k] = v
    return P.Settings.from_dict(d)


def overrides_from_args(args) -> list[str]:
    out = list(getattr(args, "set", None) or [])
    for key in ("exposure", "gain", "offset", "roi", "mode", "trigger", "pattern"):
        v = getattr(args, key, None)
        if v is not None:
            out.append(f"{key}={v}")
    return out


# --- helpers -----------------------------------------------------------------


def open_camera(args) -> Camera:
    return Camera(index=args.index, serial=args.serial)


def progress_bar(done: int, total: int) -> None:
    if not sys.stderr.isatty():
        return
    n = 30 * done // total
    sys.stderr.write(f"\r  uploading FPGA logic [{'#' * n}{'.' * (30 - n)}] {100 * done // total:3d}%")
    if done == total:
        sys.stderr.write("\n")
    sys.stderr.flush()


def ensure_logic(cam: Camera, args) -> None:
    if args.reload or not cam.fpga_configured:
        print(f"loading FPGA logic {logic_path(args.logic).name} ...", file=sys.stderr)
        t = cam.load_logic(args.logic, progress_bar)
        print(f"FPGA configured in {t:.1f} s", file=sys.stderr)


def output_name(pattern: str, i: int, count: int) -> str:
    if "{" in pattern:
        return pattern.format(i=i, n=i, t=time.strftime("%Y%m%d-%H%M%S"))
    if count == 1:
        return pattern
    p = Path(pattern)
    return str(p.with_name(f"{p.stem}_{i:04d}{p.suffix}"))


# --- commands ----------------------------------------------------------------


def cmd_list(args) -> int:
    devs = find_devices()
    if not devs:
        print("no camera found")
        return 1
    for i, d in enumerate(devs):
        try:
            with Camera(index=i) as cam:
                inf = cam.info()
            print(
                f"[{i}] bus {inf.bus} addr {inf.address}  {inf.manufacturer} {inf.product}  "
                f"serial {inf.serial}  camera# {inf.camera_number}  "
                f"FPGA {'loaded' if inf.fpga_configured else 'empty'}"
            )
        except Exception as e:  # keep listing other cameras
            print(f"[{i}] bus {d.bus} addr {d.address}  (cannot open: {e})")
    return 0


def cmd_info(args) -> int:
    with open_camera(args) as cam:
        inf = cam.info()
        st = cam.status()
    serial = inf.serial
    print(f"manufacturer    {inf.manufacturer}")
    print(f"product         {inf.product}  (USB {P.VENDOR_ID:04x}:{P.PRODUCT_ID:04x}, bus {inf.bus} addr {inf.address})")
    print(f"serial          {serial}")
    if "FV" in serial:
        print(f"firmware        {serial.split('FV')[-1].strip()}")
    print(f"camera number   {inf.camera_number}")
    print(f"FPGA            {'configured' if inf.fpga_configured else 'not configured (run: ccam load)'}")
    print(f"status bytes    {st.hex(' ')}")
    print(f"sensor          IBIS4 {P.SENSOR_WIDTH}x{P.SENSOR_HEIGHT}, 12-bit")
    return 0


def cmd_status(args) -> int:
    with open_camera(args) as cam:
        st = cam.status()
    print(json.dumps({"fpga_configured": st[0] == 1, "raw": st.hex()}))
    return 0


def cmd_load(args) -> int:
    args.reload = True
    with open_camera(args) as cam:
        ensure_logic(cam, args)
    return 0


def cmd_get(args) -> int:
    s = load_profile(args.profile)
    if args.json:
        print(json.dumps(s.to_dict(), indent=2))
    else:
        for k, v in s.to_dict().items():
            print(f"{k:18s} {v}")
        print(f"\n(profile: {args.profile}{'' if args.profile.is_file() else ', defaults'})")
    return 0


def cmd_set(args) -> int:
    s = P.Settings() if args.defaults else load_profile(args.profile)
    s = apply_overrides(s, args.assignments)
    save_profile(args.profile, s)
    print(f"saved {args.profile}")
    if args.apply:
        with open_camera(args) as cam:
            ensure_logic(cam, args)
            cam.configure(s)
        print("applied to camera")
    return 0


def cmd_apply(args) -> int:
    s = apply_overrides(load_profile(args.profile), overrides_from_args(args))
    with open_camera(args) as cam:
        ensure_logic(cam, args)
        cam.configure(s)
    print("settings applied")
    return 0


def cmd_grab(args) -> int:
    s = apply_overrides(load_profile(args.profile), overrides_from_args(args))
    ext = Path(args.output).suffix.lower().lstrip(".")
    if ext not in FORMATS:
        raise CameraError(f"output must end in one of: {', '.join('.' + f for f in FORMATS)}")
    bits = s.mode.bits
    with open_camera(args) as cam:
        ensure_logic(cam, args)
        if s.trigger == "external":
            print("armed, waiting for external trigger ...", file=sys.stderr)
        t0 = time.monotonic()
        for i, img in enumerate(
            cam.grab(s, count=args.count, timeout_ms=args.timeout, keep_flags=args.keep_flags)
        ):
            name = output_name(args.output, i, args.count)
            save(name, img, bits, scale=args.scale)
            if not args.quiet:
                print(f"{name}: {img.shape[1]}x{img.shape[0]} {bits}-bit  {stats(img, bits)}")
        if args.count > 1 and not args.quiet:
            dt = time.monotonic() - t0
            print(f"{args.count} frames in {dt:.2f} s ({args.count / dt:.1f} fps)")
    return 0


def cmd_live(args) -> int:
    try:
        from . import gui
    except ImportError as e:
        raise CameraError(f"the live UI needs PySide6: pip install 'ccam[gui]' ({e})") from None
    s = apply_overrides(load_profile(args.profile), overrides_from_args(args))
    return gui.run(s, args.profile, index=args.index, serial=args.serial, logic=args.logic)


def cmd_reset(args) -> int:
    with open_camera(args) as cam:
        cam.abort()
    print("acquisition aborted, image FIFO flushed")
    return 0


def cmd_eeprom(args) -> int:
    with open_camera(args) as cam:
        data = cam.dump_eeprom(args.size)
    Path(args.output).write_bytes(data)
    print(f"read {len(data)} bytes of EEPROM into {args.output} (read-only)")
    return 0


def cmd_logic(args) -> int:
    for name in bundled_logic():
        print(name + ("  (default)" if name == "bci4-3u20nf.ttb" else ""))
    return 0


# --- argument parsing --------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ccam", description=__doc__)
    p.add_argument("--version", action="version", version=f"ccam {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-i", "--index", type=int, default=0, help="camera index if several are attached")
    common.add_argument("--serial", help="select camera by USB serial string")
    common.add_argument("--profile", type=Path, default=DEFAULT_PROFILE, help=f"settings file (default {DEFAULT_PROFILE})")
    common.add_argument("--logic", help="FPGA logic file (.ttb) or bundled name")
    common.add_argument("--reload", action="store_true", help="upload FPGA logic even if already loaded")

    quick = argparse.ArgumentParser(add_help=False)
    quick.add_argument("-e", "--exposure", help="exposure, e.g. 20ms, 500us, 1.5s")
    quick.add_argument("-g", "--gain", type=int, help="analog gain 0..15")
    quick.add_argument("--offset", type=int, help="analog offset 0..255")
    quick.add_argument("--roi", help="window x,y,width,height or 'full'")
    quick.add_argument("--mode", choices=list(P.DATA_MODES), help="pixel format (default 12)")
    quick.add_argument("--trigger", choices=list(P.TRIGGERS), help="software or external trigger")
    quick.add_argument("--pattern", choices=list(P.TEST_PATTERNS), help="sensor-free test pattern")
    quick.add_argument("-s", "--set", action="append", metavar="KEY=VALUE", help="any other setting (repeatable)")

    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", parents=[common], help="list attached cameras").set_defaults(func=cmd_list)
    sub.add_parser("info", parents=[common], help="show camera identity and state").set_defaults(func=cmd_info)
    sub.add_parser("status", parents=[common], help="raw status as JSON").set_defaults(func=cmd_status)
    sub.add_parser("load", parents=[common], help="upload FPGA logic").set_defaults(func=cmd_load)
    sub.add_parser("logic", help="list bundled FPGA logic files").set_defaults(func=cmd_logic)

    g = sub.add_parser("get", parents=[common], help="show the saved settings")
    g.add_argument("--json", action="store_true")
    g.set_defaults(func=cmd_get)

    s = sub.add_parser("set", parents=[common], help="change saved settings: ccam set exposure=20ms gain=2")
    s.add_argument("assignments", nargs="*", metavar="KEY=VALUE")
    s.add_argument("--defaults", action="store_true", help="start from factory defaults")
    s.add_argument("--apply", action="store_true", help="also send them to the camera now")
    s.set_defaults(func=cmd_set)

    sub.add_parser("apply", parents=[common, quick], help="send settings to the camera").set_defaults(func=cmd_apply)

    gr = sub.add_parser("grab", parents=[common, quick], help="capture frame(s) to file")
    gr.add_argument("-o", "--output", default="frame.tiff", help="file name; .tiff .png .pgm .npy .raw; may contain {i} {t}")
    gr.add_argument("-n", "--count", type=int, default=1)
    gr.add_argument("--timeout", type=int, help="per-frame timeout in ms (default exposure + 2 s)")
    gr.add_argument("--scale", action="store_true", help="shift 12-bit values to fill 16 bits")
    gr.add_argument("--keep-flags", action="store_true", help="keep line/frame marker bits (debug)")
    gr.add_argument("-q", "--quiet", action="store_true")
    gr.set_defaults(func=cmd_grab)

    for name in ("live", "gui"):
        sub.add_parser(
            name, parents=[common, quick], help="live view with all parameters adjustable (Qt window)"
        ).set_defaults(func=cmd_live)

    sub.add_parser("reset", parents=[common], help="abort acquisition, flush FIFO").set_defaults(func=cmd_reset)

    e = sub.add_parser("eeprom", parents=[common], help="dump the configuration EEPROM (read-only)")
    e.add_argument("-o", "--output", default="eeprom.bin")
    e.add_argument("--size", type=int, default=8192)
    e.set_defaults(func=cmd_eeprom)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (CameraError, ValueError) as e:
        print(f"ccam: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
