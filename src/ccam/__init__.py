"""Configure and read out C-Cam BCi4 USB cameras on macOS and Linux."""

__version__ = "0.1.0"

from .device import Camera, CameraError, decode_frame, find_devices  # noqa: E402,F401
from .protocol import Settings, Window  # noqa: E402,F401
