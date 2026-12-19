"""Live view with interactive tuning of every camera parameter (Qt)."""

from __future__ import annotations

import math
import sys
import threading
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QPoint, QRect, QSize, Qt, QThread, Signal
from PySide6.QtGui import QAction, QColor, QImage, QKeySequence, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from . import protocol as P
from .device import Camera, CameraError, Cancelled
from .imageio import save, stats

EXPOSURE_MIN_US = 1
EXPOSURE_SLIDER_MAX_US = 10_000_000  # slider covers 1 µs .. 10 s, the spin box goes further
SLIDER_STEPS = 1000


# --- capture thread ---------------------------------------------------------


class CaptureWorker(QThread):
    frame = Signal(object, object, float)  # image, settings used, fps
    message = Signal(str)
    failed = Signal(str)
    fpga_progress = Signal(int, int)
    fpga_state = Signal(bool)

    def __init__(self, settings: P.Settings, index: int, serial: str | None, logic: str | None):
        super().__init__()
        self._lock = threading.Lock()
        self._settings = settings
        self._dirty = True
        self._stop = False
        self._paused = False
        self._reload = False
        self.index, self.serial, self.logic = index, serial, logic

    # called from the GUI thread
    def update_settings(self, s: P.Settings) -> None:
        with self._lock:
            self._settings, self._dirty = s, True

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        if paused:
            with self._lock:
                self._dirty = True  # cancel a pending trigger wait

    def reload_logic(self) -> None:
        self._reload = True
        with self._lock:
            self._dirty = True

    def stop(self) -> None:
        self._stop = True

    def _take(self):
        with self._lock:
            s, d = self._settings, self._dirty
            self._dirty = False
            return s, d

    def _cancel(self) -> bool:
        return self._stop or self._dirty or self._paused

    def _load(self, cam: Camera, force: bool) -> None:
        if force or not cam.fpga_configured:
            self.message.emit("uploading FPGA logic ...")
            t = cam.load_logic(self.logic, lambda d, n: self.fpga_progress.emit(d, n))
            self.message.emit(f"FPGA configured in {t:.1f} s")
        self.fpga_state.emit(True)

    def run(self) -> None:
        try:
            cam = Camera(index=self.index, serial=self.serial)
        except Exception as e:
            self.failed.emit(str(e))
            return
        try:
            self._load(cam, force=False)
            frames, t_ref = 0, time.monotonic()
            fps = 0.0
            while not self._stop:
                if self._reload:
                    self._reload = False
                    self._load(cam, force=True)
                    with self._lock:
                        self._dirty = True
                if self._paused:
                    time.sleep(0.05)
                    continue
                s, dirty = self._take()
                if dirty:
                    frames, t_ref = 0, time.monotonic()
                    if s.trigger == "external":
                        self.message.emit("armed, waiting for external trigger ...")
                timeout = 0 if s.trigger == "external" else None
                try:
                    for img in cam.grab(s, 1, configure=dirty, timeout_ms=timeout, cancel=self._cancel):
                        frames += 1
                        dt = time.monotonic() - t_ref
                        if dt > 0.5:
                            fps, frames, t_ref = frames / dt, 0, time.monotonic()
                        self.frame.emit(img, s, fps)
                except Cancelled:
                    with self._lock:
                        self._dirty = True
                except CameraError as e:
                    self.message.emit(f"error: {e}")
                    with self._lock:
                        self._dirty = True
                    time.sleep(0.3)
        except Exception as e:  # USB unplugged etc.
            self.failed.emit(str(e))
        finally:
            try:
                cam.abort()
            except Exception:
                pass
            cam.close()


# --- widgets ---------------------------------------------------------------


class ImageView(QWidget):
    """Shows the frame scaled to fit. Hover reads pixel values, dragging
    selects a new window of interest, right click returns to full frame."""

    hovered = Signal(str)
    roi_selected = Signal(int, int, int, int)  # sensor coordinates x, y, w, h
    full_frame = Signal()

    def __init__(self):
        super().__init__()
        self.setMinimumSize(320, 256)
        self.setMouseTracking(True)
        self.qimage: QImage | None = None
        self.raw: np.ndarray | None = None
        self.origin = (0, 0)  # sensor position of the frame's top-left pixel
        self._drag: tuple[QPoint, QPoint] | None = None
        self.setCursor(Qt.CrossCursor)

    def set_frame(self, qimage: QImage, raw: np.ndarray, origin: tuple[int, int]) -> None:
        self.qimage, self.raw, self.origin = qimage, raw, origin
        self.update()

    def _target(self) -> QRect:
        if self.qimage is None:
            return QRect()
        sz = self.qimage.size().scaled(self.size(), Qt.KeepAspectRatio)
        return QRect(QPoint((self.width() - sz.width()) // 2, (self.height() - sz.height()) // 2), sz)

    def _to_pixel(self, pos: QPoint) -> tuple[int, int] | None:
        r = self._target()
        if self.raw is None or not r.contains(pos):
            return None
        h, w = self.raw.shape[:2]
        x = int((pos.x() - r.x()) * w / r.width())
        y = int((pos.y() - r.y()) * h / r.height())
        return min(x, w - 1), min(y, h - 1)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(30, 30, 30))
        if self.qimage is None:
            p.setPen(QColor(160, 160, 160))
            p.drawText(self.rect(), Qt.AlignCenter, "waiting for camera ...")
            return
        p.drawImage(self._target(), self.qimage)
        if self._drag:
            p.setPen(QPen(QColor(255, 200, 0), 1, Qt.DashLine))
            p.drawRect(QRect(*self._drag).normalized())

    def mouseMoveEvent(self, ev) -> None:
        pos = ev.position().toPoint()
        if self._drag:
            self._drag = (self._drag[0], pos)
            self.update()
        px = self._to_pixel(pos)
        if px is not None:
            x, y = px
            v = int(self.raw[y, x])
            self.hovered.emit(f"x {x + self.origin[0]}  y {y + self.origin[1]}  value {v}")

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.RightButton:
            self.full_frame.emit()
        elif ev.button() == Qt.LeftButton and self.raw is not None:
            pos = ev.position().toPoint()
            self._drag = (pos, pos)

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() != Qt.LeftButton or not self._drag:
            return
        a, b = self._drag
        self._drag = None
        self.update()
        pa, pb = self._to_pixel(a), self._to_pixel(b)
        if pa is None or pb is None:
            return
        x0, x1 = sorted((pa[0], pb[0]))
        y0, y1 = sorted((pa[1], pb[1]))
        if (x1 - x0) < 4 or (y1 - y0) < 4:
            return  # a click, not a selection
        ox, oy = self.origin
        self.roi_selected.emit(x0 + ox, y0 + oy, x1 - x0 + 1, y1 - y0 + 1)


class Histogram(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(110)
        self.counts: np.ndarray | None = None
        self.full = 4095
        self.levels = (0, 4095)

    def sizeHint(self) -> QSize:
        return QSize(300, 120)

    def set_data(self, counts: np.ndarray, full: int, levels: tuple[float, float]) -> None:
        self.counts, self.full, self.levels = counts, full, levels
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(25, 25, 25))
        if self.counts is None:
            return
        w, h = self.width(), self.height()
        c = np.log1p(self.counts.astype(np.float64))
        c = c / max(c.max(), 1e-9)
        n = len(c)
        p.setPen(QColor(170, 170, 170))
        for i, v in enumerate(c):
            x = int(i * w / n)
            p.drawLine(x, h, x, h - int(v * (h - 4)))
        p.setPen(QPen(QColor(255, 200, 0), 1))
        for lv in self.levels:
            x = int(lv / self.full * w)
            p.drawLine(x, 0, x, h)
        if self.counts[-1] > 0:
            p.fillRect(w - 4, 0, 4, h, QColor(220, 40, 40))


class SliderSpin(QWidget):
    """Integer slider coupled to a spin box."""

    changed = Signal(int)

    def __init__(self, lo: int, hi: int, value: int):
        super().__init__()
        self.slider = QSlider(Qt.Horizontal)
        self.spin = QSpinBox()
        for w in (self.slider, self.spin):
            w.setRange(lo, hi)
            w.setValue(value)
        self.spin.setMinimumWidth(70)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.spin)
        self.slider.valueChanged.connect(self._from_slider)
        self.spin.valueChanged.connect(self._from_spin)

    def _from_slider(self, v: int) -> None:
        if self.spin.value() != v:
            self.spin.setValue(v)

    def _from_spin(self, v: int) -> None:
        if self.slider.value() != v:
            self.slider.blockSignals(True)
            self.slider.setValue(v)
            self.slider.blockSignals(False)
        self.changed.emit(v)

    def value(self) -> int:
        return self.spin.value()

    def set_value(self, v: int) -> None:
        self.spin.setValue(v)


class ExposureControl(QWidget):
    """Logarithmic slider plus a millisecond spin box."""

    changed = Signal(int)  # microseconds

    def __init__(self, us: int):
        super().__init__()
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, SLIDER_STEPS)
        self.spin = QDoubleSpinBox()
        self.spin.setDecimals(3)
        self.spin.setSuffix(" ms")
        self.spin.setRange(EXPOSURE_MIN_US / 1000, P.INTEGRATION_MAX_US / 1000)
        self.spin.setKeyboardTracking(False)
        self.spin.setMinimumWidth(110)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.spin)
        self.slider.valueChanged.connect(self._from_slider)
        self.spin.valueChanged.connect(self._from_spin)
        self.set_value(us)

    @staticmethod
    def _to_pos(us: int) -> int:
        span = math.log10(EXPOSURE_SLIDER_MAX_US / EXPOSURE_MIN_US)
        f = math.log10(max(us, EXPOSURE_MIN_US) / EXPOSURE_MIN_US) / span
        return round(min(f, 1.0) * SLIDER_STEPS)

    @staticmethod
    def _to_us(pos: int) -> int:
        span = math.log10(EXPOSURE_SLIDER_MAX_US / EXPOSURE_MIN_US)
        return max(EXPOSURE_MIN_US, round(EXPOSURE_MIN_US * 10 ** (pos / SLIDER_STEPS * span)))

    def _from_slider(self, pos: int) -> None:
        us = self._to_us(pos)
        self.spin.blockSignals(True)
        self.spin.setValue(us / 1000)
        self.spin.blockSignals(False)
        self.changed.emit(us)

    def _from_spin(self, ms: float) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(self._to_pos(round(ms * 1000)))
        self.slider.blockSignals(False)
        self.changed.emit(self.value())

    def value(self) -> int:
        return max(EXPOSURE_MIN_US, round(self.spin.value() * 1000))

    def set_value(self, us: int) -> None:
        self.spin.blockSignals(True)
        self.slider.blockSignals(True)
        self.spin.setValue(us / 1000)
        self.slider.setValue(self._to_pos(us))
        self.spin.blockSignals(False)
        self.slider.blockSignals(False)


# --- main window -----------------------------------------------------------

TRIGGER_FLAG_NAMES = [
    (P.TRIGGER_INVERT_IN, "invert trigger in"),
    (P.TRIGGER_INVERT_OUT, "invert trigger out"),
    (P.TRIGGER_ARM, "arm"),
    (P.TRIGGER_ARMED_OUTPUT, "armed output"),
    (P.TRIGGER_EDGE, "edge triggered"),
    (P.TRIGGER_MASTER_OUTPUT, "master output"),
]


class MainWindow(QMainWindow):
    def __init__(self, settings: P.Settings, profile: Path, index: int, serial: str | None, logic: str | None):
        super().__init__()
        self.setWindowTitle("ccam – BCi4 live")
        self.profile = profile
        self.settings = settings
        self.last: tuple[np.ndarray, P.Settings] | None = None
        self._loading = False

        self.view = ImageView()
        self.hist = Histogram()
        self.status_fps = QLabel("–")
        self.status_stats = QLabel("")
        self.status_pixel = QLabel("")
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(200)
        self.progress.hide()
        sb = self.statusBar()
        sb.addWidget(self.status_fps)
        sb.addWidget(self.status_stats, 1)
        sb.addPermanentWidget(self.status_pixel)
        sb.addPermanentWidget(self.progress)

        panel = self._build_panel()
        scroll = QScrollArea()
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(panel.sizeHint().width() + scroll.verticalScrollBar().sizeHint().width() + 4)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(self.view, 1)
        ll.addWidget(self.hist)
        split = QSplitter()
        split.addWidget(left)
        split.addWidget(scroll)
        split.setStretchFactor(0, 1)
        self.setCentralWidget(split)
        self.resize(1400, 900)
        self._build_menu()

        self.view.hovered.connect(self.status_pixel.setText)
        self.view.roi_selected.connect(self._set_roi)
        self.view.full_frame.connect(lambda: self._set_roi(0, 0, P.SENSOR_WIDTH, P.SENSOR_HEIGHT))

        self._load_widgets(settings)
        self.worker = CaptureWorker(settings, index, serial, logic)
        self.worker.frame.connect(self._on_frame)
        self.worker.message.connect(lambda m: self.statusBar().showMessage(m, 5000))
        self.worker.failed.connect(self._on_failed)
        self.worker.fpga_progress.connect(self._on_progress)
        self.worker.start()

    # -- layout ------------------------------------------------------------

    def _build_panel(self) -> QWidget:
        panel = QWidget()
        lay = QVBoxLayout(panel)

        run = QHBoxLayout()
        self.btn_run = QPushButton("Pause")
        self.btn_run.setCheckable(True)
        self.btn_run.toggled.connect(self._toggle_pause)
        btn_snap = QPushButton("Save frame…")
        btn_snap.clicked.connect(self._save_frame)
        run.addWidget(self.btn_run)
        run.addWidget(btn_snap)
        lay.addLayout(run)

        g = QGroupBox("Exposure")
        f = QFormLayout(g)
        self.w_exposure = ExposureControl(self.settings.exposure_us)
        f.addRow("integration", self.w_exposure)
        self.lbl_fps_est = QLabel()
        f.addRow("max frame rate", self.lbl_fps_est)
        lay.addWidget(g)

        g = QGroupBox("Analog")
        f = QFormLayout(g)
        self.w_gain = SliderSpin(0, 15, 0)
        self.w_offset = SliderSpin(0, 255, 0)
        self.w_precharge = SliderSpin(0, 255, 0)
        self.w_anaval3 = SliderSpin(0, 255, 0)
        self.lbl_gain = QLabel()
        f.addRow("gain", self.w_gain)
        f.addRow("", self.lbl_gain)
        f.addRow("offset", self.w_offset)
        f.addRow("pixel precharge", self.w_precharge)
        f.addRow("ADC centre (anaval3)", self.w_anaval3)
        lay.addWidget(g)

        g = QGroupBox("Sensor")
        f = QFormLayout(g)
        self.w_unity = QCheckBox("unity gain (show log response)")
        self.w_slowcal = QCheckBox("slow calibration")
        self.w_flash = QCheckBox("flash mode")
        self.w_mode = QComboBox()
        self.w_mode.addItems(list(P.DATA_MODES))
        self.w_pattern = QComboBox()
        self.w_pattern.addItems(list(P.TEST_PATTERNS))
        f.addRow(self.w_unity)
        f.addRow(self.w_slowcal)
        f.addRow(self.w_flash)
        f.addRow("data mode", self.w_mode)
        f.addRow("test pattern", self.w_pattern)
        lay.addWidget(g)

        g = QGroupBox("Window of interest")
        f = QFormLayout(g)
        self.w_x, self.w_y = QSpinBox(), QSpinBox()
        self.w_w, self.w_h = QSpinBox(), QSpinBox()
        self.w_x.setRange(0, P.SENSOR_WIDTH - 1)
        self.w_y.setRange(0, P.SENSOR_HEIGHT - 1)
        self.w_w.setRange(2, P.SENSOR_WIDTH)
        self.w_h.setRange(2, P.SENSOR_HEIGHT)
        for w in (self.w_x, self.w_y, self.w_w, self.w_h):
            w.setKeyboardTracking(False)
        row = QHBoxLayout()
        for lbl, w in (("x", self.w_x), ("y", self.w_y)):
            row.addWidget(QLabel(lbl))
            row.addWidget(w)
        f.addRow(row)
        row = QHBoxLayout()
        for lbl, w in (("w", self.w_w), ("h", self.w_h)):
            row.addWidget(QLabel(lbl))
            row.addWidget(w)
        f.addRow(row)
        row = QHBoxLayout()
        b_full = QPushButton("Full")
        b_full.clicked.connect(lambda: self._set_roi(0, 0, P.SENSOR_WIDTH, P.SENSOR_HEIGHT))
        b_center = QPushButton("Centre 640×512")
        b_center.clicked.connect(lambda: self._set_roi(320, 256, 640, 512))
        row.addWidget(b_full)
        row.addWidget(b_center)
        f.addRow(row)
        f.addRow(QLabel("drag on the image to select, right-click for full frame"))
        lay.addWidget(g)

        g = QGroupBox("Trigger && flash")
        f = QFormLayout(g)
        self.w_trigger = QComboBox()
        self.w_trigger.addItems(list(P.TRIGGERS))
        f.addRow("trigger", self.w_trigger)
        self.w_flags = {}
        for bit, name in TRIGGER_FLAG_NAMES:
            cb = QCheckBox(name)
            self.w_flags[bit] = cb
            f.addRow(cb)
        self.w_fdelay, self.w_fwidth = QSpinBox(), QSpinBox()
        for w in (self.w_fdelay, self.w_fwidth):
            w.setRange(0, 0xFFFFFF // P.CLOCK_PER_US)
            w.setSuffix(" µs")
            w.setKeyboardTracking(False)
        f.addRow("flash delay", self.w_fdelay)
        f.addRow("flash width", self.w_fwidth)
        lay.addWidget(g)

        g = QGroupBox("Display")
        f = QFormLayout(g)
        self.w_auto = QCheckBox("auto contrast")
        self.w_auto.setChecked(True)
        self.w_black = SliderSpin(0, 4095, 0)
        self.w_white = SliderSpin(0, 4095, 4095)
        self.w_sat = QCheckBox("mark saturated pixels red")
        self.w_sat.setChecked(True)
        self.w_gamma = QDoubleSpinBox()
        self.w_gamma.setRange(0.2, 5.0)
        self.w_gamma.setSingleStep(0.1)
        self.w_gamma.setValue(1.0)
        f.addRow(self.w_auto)
        f.addRow("black level", self.w_black)
        f.addRow("white level", self.w_white)
        f.addRow("gamma", self.w_gamma)
        f.addRow(self.w_sat)
        lay.addWidget(g)

        row = QHBoxLayout()
        for text, slot in (
            ("Save profile", self._save_profile),
            ("Load…", self._load_profile),
            ("Defaults", self._defaults),
            ("Reload FPGA", lambda: self.worker.reload_logic()),
        ):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        lay.addLayout(row)
        lay.addStretch(1)

        # every camera control funnels into _changed
        self.w_exposure.changed.connect(self._changed)
        for w in (self.w_gain, self.w_offset, self.w_precharge, self.w_anaval3):
            w.changed.connect(self._changed)
        for w in (self.w_unity, self.w_slowcal, self.w_flash, *self.w_flags.values()):
            w.toggled.connect(self._changed)
        for w in (self.w_mode, self.w_pattern, self.w_trigger):
            w.currentTextChanged.connect(self._changed)
        for w in (self.w_x, self.w_y, self.w_w, self.w_h, self.w_fdelay, self.w_fwidth):
            w.valueChanged.connect(self._changed)
        self.w_black.changed.connect(lambda _v: self.w_auto.setChecked(False))
        self.w_white.changed.connect(lambda _v: self.w_auto.setChecked(False))
        return panel

    def _build_menu(self) -> None:
        m = self.menuBar().addMenu("&File")
        for text, key, slot in (
            ("Save frame…", QKeySequence.Save, self._save_frame),
            ("Save profile", QKeySequence("Ctrl+Shift+S"), self._save_profile),
            ("Load profile…", QKeySequence.Open, self._load_profile),
            ("Quit", QKeySequence.Quit, self.close),
        ):
            a = QAction(text, self)
            a.setShortcut(key)
            a.triggered.connect(slot)
            m.addAction(a)
        a = QAction("Pause / resume", self)
        a.setShortcut(QKeySequence(Qt.Key_Space))
        a.triggered.connect(self.btn_run.toggle)
        self.addAction(a)

    # -- settings <-> widgets ------------------------------------------------

    def _load_widgets(self, s: P.Settings) -> None:
        self._loading = True
        try:
            self.w_exposure.set_value(s.exposure_us)
            self.w_gain.set_value(s.gain)
            self.w_offset.set_value(s.offset)
            self.w_precharge.set_value(s.precharge)
            self.w_anaval3.set_value(s.anaval3)
            self.w_unity.setChecked(s.unity_gain)
            self.w_slowcal.setChecked(s.slow_calibration)
            self.w_flash.setChecked(s.flash)
            self.w_mode.setCurrentText(s.data_mode)
            self.w_pattern.setCurrentText(s.test_pattern)
            self.w_trigger.setCurrentText(s.trigger)
            for bit, cb in self.w_flags.items():
                cb.setChecked(bool(s.trigger_flags & bit))
            self.w_fdelay.setValue(s.flash_delay_us)
            self.w_fwidth.setValue(s.flash_width_us)
            w = s.window
            self.w_x.setValue(w.x0)
            self.w_y.setValue(w.y0)
            self.w_w.setValue(w.width)
            self.w_h.setValue(w.height)
        finally:
            self._loading = False
        self._update_info(s)

    def _read_widgets(self) -> P.Settings:
        x, y = self.w_x.value(), self.w_y.value()
        w = min(self.w_w.value(), P.SENSOR_WIDTH - x)
        h = min(self.w_h.value(), P.SENSOR_HEIGHT - y)
        flags = sum(bit for bit, cb in self.w_flags.items() if cb.isChecked())
        return P.Settings(
            exposure_us=self.w_exposure.value(),
            gain=self.w_gain.value(),
            offset=self.w_offset.value(),
            precharge=self.w_precharge.value(),
            anaval3=self.w_anaval3.value(),
            data_mode=self.w_mode.currentText(),
            test_pattern=self.w_pattern.currentText(),
            window=P.Window.from_xywh(x, y, w, h),
            trigger=self.w_trigger.currentText(),
            trigger_flags=flags,
            flash_delay_us=self.w_fdelay.value(),
            flash_width_us=self.w_fwidth.value(),
            unity_gain=self.w_unity.isChecked(),
            slow_calibration=self.w_slowcal.isChecked(),
            flash=self.w_flash.isChecked(),
        )

    def _changed(self, *_):
        if self._loading:
            return
        try:
            s = self._read_widgets()
        except ValueError as e:
            self.statusBar().showMessage(f"invalid setting: {e}", 5000)
            return
        self.settings = s
        self._update_info(s)
        self.worker.update_settings(s)

    def _update_info(self, s: P.Settings) -> None:
        w = s.window
        read_us = (6.3 + w.width / 20) * w.height
        self.lbl_fps_est.setText(f"{1e6 / (read_us + s.exposure_us):.1f} fps (sensor limit)")
        dc = 1.074 * 2 ** (0.246 * (s.gain + 1))
        self.lbl_gain.setText(f"DC gain ×{dc:.2f}")
        self._set_level_range(s.mode.bits)

    def _set_level_range(self, bits: int) -> None:
        """Adapt the black/white level controls to a new bit depth, keeping
        manual levels at the same relative brightness."""
        full = (1 << bits) - 1
        old_full = self.w_white.spin.maximum()
        if full == old_full:
            return
        factor = (full + 1) / (old_full + 1)
        black, white = self.w_black.value(), self.w_white.value()
        for sl, v in ((self.w_black, black), (self.w_white, white)):
            sl.blockSignals(True)
            sl.slider.setMaximum(full)
            sl.spin.setMaximum(full)
            sl.set_value(min(full, round(v * factor)))
            sl.blockSignals(False)

    def _set_roi(self, x: int, y: int, w: int, h: int) -> None:
        self._loading = True
        self.w_x.setValue(x)
        self.w_y.setValue(y)
        self.w_w.setValue(w)
        self.w_h.setValue(h)
        self._loading = False
        self._changed()

    # -- frames ------------------------------------------------------------------

    def _on_frame(self, img: np.ndarray, s: P.Settings, fps: float) -> None:
        # A display problem must never take down the live view.
        try:
            self._show_frame(img, s, fps)
        except Exception as e:
            self.statusBar().showMessage(f"display error: {e}", 5000)

    def _show_frame(self, img: np.ndarray, s: P.Settings, fps: float) -> None:
        self.last = (img, s)
        bits = s.mode.bits
        full = (1 << bits) - 1
        self._set_level_range(bits)  # frames may still be in the old format
        img_disp = np.minimum(img, full)
        sample = img[::4, ::4] if img.size > 65536 else img
        if self.w_auto.isChecked():
            lo, hi = np.percentile(sample, [0.5, 99.5])
            hi = max(hi, lo + 1)
            self.w_black.blockSignals(True)
            self.w_white.blockSignals(True)
            self.w_black.set_value(int(lo))
            self.w_white.set_value(int(hi))
            self.w_black.blockSignals(False)
            self.w_white.blockSignals(False)
        lo, hi = self.w_black.value(), max(self.w_white.value(), self.w_black.value() + 1)

        idx = np.arange(full + 1, dtype=np.float32)
        lut = np.clip((idx - lo) / (hi - lo), 0, 1) ** (1 / self.w_gamma.value())
        lut = (lut * 255).astype(np.uint8)
        gray = lut[img_disp]
        if self.w_sat.isChecked() and (img_disp >= full).any():
            rgb = np.repeat(gray[:, :, None], 3, axis=2)
            rgb[img_disp >= full] = (230, 30, 30)
            rgb = np.ascontiguousarray(rgb)
            q = QImage(rgb.data, rgb.shape[1], rgb.shape[0], rgb.strides[0], QImage.Format_RGB888).copy()
        else:
            gray = np.ascontiguousarray(gray)
            q = QImage(gray.data, gray.shape[1], gray.shape[0], gray.strides[0], QImage.Format_Grayscale8).copy()
        self.view.set_frame(q, img, (s.window.x0, s.window.y0))

        counts, _ = np.histogram(sample, bins=256, range=(0, full + 1))
        counts[-1] = int((img >= full).sum())
        self.hist.set_data(counts, full, (lo, hi))
        self.status_fps.setText(f"{fps:5.1f} fps")
        self.status_stats.setText(f"{img.shape[1]}×{img.shape[0]}  {stats(img, bits)}")

    def _on_progress(self, done: int, total: int) -> None:
        self.progress.setVisible(done < total)
        self.progress.setMaximum(total)
        self.progress.setValue(done)

    def _on_failed(self, msg: str) -> None:
        QMessageBox.critical(self, "Camera error", msg)
        self.statusBar().showMessage(f"camera stopped: {msg}")

    # -- actions --------------------------------------------------------------

    def _toggle_pause(self, paused: bool) -> None:
        self.btn_run.setText("Resume" if paused else "Pause")
        self.worker.set_paused(paused)

    def _save_frame(self) -> None:
        if self.last is None:
            return
        img, s = self.last
        name, _ = QFileDialog.getSaveFileName(
            self,
            "Save frame",
            time.strftime("ccam-%Y%m%d-%H%M%S.tiff"),
            "TIFF (*.tiff *.tif);;PNG (*.png);;PGM (*.pgm);;NumPy (*.npy);;Raw (*.raw)",
        )
        if name:
            try:
                save(name, img, s.mode.bits)
                self.statusBar().showMessage(f"saved {name}", 5000)
            except Exception as e:
                QMessageBox.warning(self, "Save failed", str(e))

    def _save_profile(self) -> None:
        from .cli import save_profile

        save_profile(self.profile, self.settings)
        self.statusBar().showMessage(f"profile saved to {self.profile}", 5000)

    def _load_profile(self) -> None:
        from .cli import load_profile

        name, _ = QFileDialog.getOpenFileName(self, "Load profile", str(self.profile.parent), "JSON (*.json)")
        if not name:
            return
        try:
            s = load_profile(Path(name))
        except Exception as e:
            QMessageBox.warning(self, "Load failed", str(e))
            return
        self._load_widgets(s)
        self._changed()

    def _defaults(self) -> None:
        self._load_widgets(P.Settings())
        self._changed()

    def closeEvent(self, ev) -> None:
        self.worker.stop()
        self.worker.wait(5000)
        super().closeEvent(ev)


def run(settings: P.Settings, profile: Path, index: int = 0, serial: str | None = None, logic: str | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("ccam")
    win = MainWindow(settings, profile, index, serial, logic)
    win.show()
    return app.exec()
