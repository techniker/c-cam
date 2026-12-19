# ccam

Configure and read out **C-Cam Technologies BCi4 USB 2.0 cameras** (e.g. BCi4-U-M-20-LP)
on macOS and Linux. No vendor driver needed: `ccam` talks to the camera directly via libusb.

Tested with: BCi4-U-M-20-LP, USB ID `1593:0000` ("Vector BCUSBBi"), firmware FV0200, on macOS (Apple Silicon).

## Install

```sh
# macOS
brew install libusb
# Debian / Ubuntu
sudo apt install libusb-1.0-0

python3 -m venv .venv
.venv/bin/pip install '.[gui]'     # without [gui]: command line only
```

On **Linux**, allow non-root access once:

```sh
sudo cp udev/99-ccam.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger
```

## Quick start

```sh
ccam list                          # attached cameras
ccam info                          # serial, firmware, FPGA state
ccam grab -o frame.tiff            # one 1280x1024 12-bit frame
ccam grab -e 50ms -g 4 -o bright.tiff
ccam grab -n 100 -o run/img_{i:04d}.tiff
ccam grab --roi 320,256,640,512 -o roi.png
ccam live                          # live view with every parameter adjustable
```

The camera's FPGA is empty after every power-up. `ccam` uploads the logic
automatically when needed (about 7 s). `ccam load` forces it.

## Live view

`ccam live` (or `ccam gui`) opens a window with the running camera image and a panel
holding every parameter. Changes take effect with the next frame.

- **Exposure**: logarithmic slider (1 µs – 10 s) and exact value in ms (up to 107 s);
  shows the sensor's maximum frame rate for the current exposure and window
- **Analog**: gain (with resulting DC gain), offset, pixel precharge, ADC centre voltage
- **Sensor**: unity gain (log response), slow calibration, flash mode, data mode, test patterns
- **Window of interest**: x/y/w/h, presets, or drag a rectangle on the image; right-click = full frame
- **Trigger & flash**: software/external trigger, all trigger flags, flash delay and width
- **Display**: auto contrast or manual black/white level, gamma, saturated pixels in red,
  log histogram; hover shows sensor coordinates and raw pixel value
- Pause/resume (space), save frame (Ctrl/Cmd+S, 12-bit TIFF/PNG/…), save/load profile,
  reset to defaults, reload FPGA logic

The window starts from the saved profile; *Save profile* stores the tuned values for
`ccam grab`.

## Settings

The camera cannot report its settings back, so `ccam` keeps them in a profile
(`~/.config/ccam/settings.json`) and sends the complete set before each capture.

```sh
ccam set exposure=20ms gain=2 offset=150     # change and save
ccam set --defaults                          # back to defaults
ccam get                                     # show
ccam apply                                   # send to camera without capturing
ccam grab -s precharge=64 -s unity_gain=on   # one-off override
```

| Setting | Range | Default | Meaning |
|---|---|---|---|
| `exposure_us` (`exposure`) | 1 µs … 107 s, accepts `us`/`ms`/`s` | 15 ms | integration time |
| `gain` | 0 … 15 | 0 | sensor output amplifier, DC gain ≈ 1.074·2^(0.246·(g+1)) |
| `offset` | 0 … 255 | 150 | analog offset (black level) |
| `precharge` | 0 … 255 | 48 | pixel precharge; lower = larger full well |
| `anaval3` | 0 … 255 | 200 | ADC centre voltage / extra offset |
| `data_mode` (`mode`) | `12`, `8` | `12` | `12` = 12-bit values in uint16; `8` = top 8 bits (11..4), half the USB traffic |
| `window` (`roi`) | `x,y,w,h` or `full` | full | window of interest, 1280×1024 sensor |
| `test_pattern` (`pattern`) | `none`, `diag-x`, `diag-y`, `diag-xor` | none | FPGA test images |
| `trigger` | `software`, `external` | software | `external` waits for the opto-isolated trigger input |
| `trigger_flags` | bit mask | 16 | 1 invert in, 2 invert out, 4 arm, 8 armed output, 16 edge, 32 master output |
| `flash_delay_us`, `flash_width_us` | 0 … 419 ms | 0 | flash/strobe output pulse (0 = off) |
| `unity_gain` | on/off | off | shows the non-linear (logarithmic) part of the response |
| `slow_calibration`, `flash` | on/off | off | sensor control bits |

Frame rate ≈ 10⁶ / ((6.3 + width/20) · height + exposure_us) fps, about 14 fps at full frame.

## Output formats

`.tiff` / `.png` (16-bit grayscale, values 0…4095), `.pgm`, `.npy`, `.raw` (little-endian uint16).
`--scale` shifts 12-bit values up to fill 16 bits for viewers.

## Python API

```python
from ccam import Camera, Settings, Window

with Camera() as cam:
    cam.ensure_configured()                       # upload FPGA logic if needed
    s = Settings(exposure_us=20000, gain=2, window=Window.from_xywh(0, 0, 640, 512))
    for img in cam.grab(s, count=10):             # numpy uint16 arrays
        print(img.mean())
```

## Notes

- The FPGA logic files in `src/ccam/logic/` are C-Cam's (from the vendor SDK CD);
  `bci4-3u20nf.ttb` is the default and the one the vendor samples use for this camera.
- `ccam` never writes the camera's EEPROM. Everything it sets is lost on unplug.
- Protocol details: [docs/PROTOCOL.md](docs/PROTOCOL.md).
