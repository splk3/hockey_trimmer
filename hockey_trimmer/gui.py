"""A guided desktop workflow for reviewing and trimming one hockey game."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from PySide6.QtCore import QEventLoop, QPoint, QRect, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QImage, QPainter, QPen, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .cli import analyze_video, format_seconds
from .detector import ScoreboardDetector
from .gui_backend import (
    Cancelled,
    check_dependencies,
    choose_concat_dir,
    export_video,
    prepare_video,
)
from .ocr import OverlayTemplateMatcher
from .trimmer import (
    OperationCancelled,
    extract_frame_at_timestamp,
    probe_video,
)

EXPORT_MODES = (
    (
        "Fast copy (lossless, keyframe-snapped)",
        False,
        False,
        "fast copy (cuts may move to keyframes)",
    ),
    (
        "Re-encode H.264 (frame-accurate)",
        True,
        False,
        "H.264 re-encode for precise cuts",
    ),
    (
        "Re-encode HEVC / H.265 (smaller file, copied audio)",
        False,
        True,
        "HEVC (H.265) re-encode with copied audio",
    ),
)

STEP_DELTAS = (-15, -5, -1, 1, 5, 15)


class Worker(QThread):
    progress = Signal(str, int)
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.stop_requested = threading.Event()

    def run(self):
        try:
            result = self.operation(self)
            if self.stop_requested.is_set():
                raise Cancelled()
            self.succeeded.emit(result)
        except (Cancelled, OperationCancelled):
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


def image_pixmap(image):
    image = image.convert("RGB")
    data = image.tobytes("raw", "RGB")
    return QPixmap.fromImage(
        QImage(
            data,
            image.width,
            image.height,
            image.width * 3,
            QImage.Format_RGB888,
        )
    )


def analysis_progress_percent(phase, timestamp, duration):
    """Map scan and refinement phases monotonically onto 0..100."""
    if duration <= 0:
        return 0
    ratio = max(0.0, min(1.0, timestamp / duration))
    if phase == "scan":
        return int(ratio * 90)
    if phase == "refine_start":
        return 90 + int(ratio * 5)
    if phase == "refine_end":
        return 95 + int(ratio * 5)
    return min(100, int(ratio * 100))


class RoiImage(QLabel):
    changed = Signal()

    def __init__(self):
        super().__init__("Capture a frame where the scoreboard is visible.")
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(320, 180)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("Scoreboard box")
        self.setAccessibleDescription(
            "Use arrow keys to move the box. Hold Shift and use arrow keys "
            "to resize its right and bottom edges."
        )
        self.image = None
        self.roi = ScoreboardDetector.PRESETS["blackbear"]["full_roi"]
        self.origin = None
        self.drag_current = None

    def set_image(self, image):
        self.image = image_pixmap(image)
        self.update()

    def image_rect(self):
        if self.image is None:
            return QRect()
        size = self.image.size().scaled(self.size(), Qt.KeepAspectRatio)
        return QRect(
            (self.width() - size.width()) // 2,
            (self.height() - size.height()) // 2,
            size.width(),
            size.height(),
        )

    def _clamp_to_image(self, point):
        rect = self.image_rect()
        x = max(rect.left(), min(rect.right(), point.x()))
        y = max(rect.top(), min(rect.bottom(), point.y()))
        return QPoint(x, y)

    def paintEvent(self, event):
        if self.image is None:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        rect = self.image_rect()
        painter.drawPixmap(rect, self.image)
        x1, y1, x2, y2 = self.roi
        painter.setPen(QPen(Qt.red, 2))
        painter.drawRect(
            QRect(
                QPoint(
                    rect.x() + int(x1 * rect.width()),
                    rect.y() + int(y1 * rect.height()),
                ),
                QPoint(
                    rect.x() + int(x2 * rect.width()),
                    rect.y() + int(y2 * rect.height()),
                ),
            )
        )
        if self.origin is not None and self.drag_current is not None:
            painter.setPen(QPen(Qt.yellow, 2, Qt.DashLine))
            painter.drawRect(QRect(self.origin, self.drag_current).normalized())

    def mousePressEvent(self, event):
        if (
            event.button() == Qt.LeftButton
            and self.image is not None
            and self.image_rect().contains(event.position().toPoint())
        ):
            point = event.position().toPoint()
            self.origin = point
            self.drag_current = point
            self.update()

    def mouseMoveEvent(self, event):
        if self.origin is None or self.image is None:
            return
        self.drag_current = self._clamp_to_image(event.position().toPoint())
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self.origin is None:
            return
        rect = self.image_rect()
        point = self._clamp_to_image(event.position().toPoint())
        selection = QRect(self.origin, point).normalized()
        self.origin = None
        self.drag_current = None
        if selection.width() < 5 or selection.height() < 5:
            self.update()
            return
        self.roi = (
            max(0.0, (selection.left() - rect.left()) / rect.width()),
            max(0.0, (selection.top() - rect.top()) / rect.height()),
            min(1.0, (selection.right() + 1 - rect.left()) / rect.width()),
            min(1.0, (selection.bottom() + 1 - rect.top()) / rect.height()),
        )
        self.update()
        self.changed.emit()

    def keyPressEvent(self, event):
        steps = {
            Qt.Key_Left: (-0.01, 0),
            Qt.Key_Right: (0.01, 0),
            Qt.Key_Up: (0, -0.01),
            Qt.Key_Down: (0, 0.01),
        }
        if self.image is None or event.key() not in steps:
            super().keyPressEvent(event)
            return
        dx, dy = steps[event.key()]
        x1, y1, x2, y2 = self.roi
        if event.modifiers() & Qt.ShiftModifier:
            new_roi = (
                x1,
                y1,
                max(min(1.0, x1 + 0.01), min(1.0, x2 + dx)) if dx else x2,
                max(min(1.0, y1 + 0.01), min(1.0, y2 + dy)) if dy else y2,
            )
        else:
            dx = max(-x1, min(1.0 - x2, dx))
            dy = max(-y1, min(1.0 - y2, dy))
            new_roi = (x1 + dx, y1 + dy, x2 + dx, y2 + dy)
        if new_roi != self.roi:
            self.roi = new_roi
            self.update()
            self.changed.emit()
        event.accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Hockey Trimmer")
        self.resize(1150, 700)
        self.temp = tempfile.TemporaryDirectory(prefix="hockey-trimmer-")
        self.worker = None
        self.source = None
        self._owned_temp_source = None
        self._active_operation = None
        self.duration = 0.0
        self.roi_confirmed = False
        self._source_widgets = []
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.build_ui()
        self.player.positionChanged.connect(self.position_changed)
        self.player.errorOccurred.connect(self.player_error)
        self.update_controls_enabled()
        missing = check_dependencies()
        if missing:
            QMessageBox.critical(
                self,
                "FFmpeg needed",
                "Install FFmpeg and FFprobe before opening a video.\n\n"
                "On Ubuntu/Debian, open Terminal and run:\n"
                "sudo apt update && sudo apt install ffmpeg\n\n"
                "Missing: " + ", ".join(missing),
            )

    def button(self, text, callback, layout):
        button = QPushButton(text)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    def build_ui(self):
        outer = QWidget()
        self.setCentralWidget(outer)
        root = QVBoxLayout(outer)
        root.addWidget(
            QLabel(
                "One game, one or more files. Prepare, confirm the scoreboard, "
                "then review the clip before exporting."
            )
        )
        splitter = QSplitter(Qt.Horizontal)
        self.splitter = splitter
        root.addWidget(splitter, 1)
        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left = QWidget()
        left_scroll.setWidget(left)
        controls = QVBoxLayout(left)
        splitter.addWidget(left_scroll)
        self.parts = QListWidget()
        self.parts.setMaximumHeight(100)
        controls.addWidget(QLabel("1. Game files (in playing order)"))
        controls.addWidget(self.parts)
        row = QHBoxLayout()
        controls.addLayout(row)
        self.button("Add files", self.add_files, row)
        self.button("Remove", self.remove_file, row)
        self.button("Up", lambda: self.move_file(-1), row)
        self.button("Down", lambda: self.move_file(1), row)
        self.button("Prepare video", self.prepare, controls)
        controls.addWidget(QLabel("2. Scoreboard setup"))
        self.preset = QComboBox()
        self.preset.addItems(list(ScoreboardDetector.PRESETS))
        self.preset.currentTextChanged.connect(self.preset_changed)
        controls.addWidget(self.preset)
        self.ocr_help = QLabel()
        self.ocr_help.setWordWrap(True)
        controls.addWidget(self.ocr_help)
        self.roi_label = QLabel()
        self.roi_label.setWordWrap(True)
        controls.addWidget(self.roi_label)
        controls.addWidget(
            QLabel(
                "Capture a visible scoreboard, then drag a box or focus it and "
                "use arrow keys to move it. Shift + arrows resize its right "
                "and bottom edges."
            )
        )
        self.roi_image = RoiImage()
        self.roi_image.changed.connect(self.roi_changed)
        controls.addWidget(self.roi_image, 1)
        roi_buttons = QHBoxLayout()
        controls.addLayout(roi_buttons)
        self.capture_button = self.button(
            "Capture current frame", self.capture_roi, roi_buttons
        )
        self.reset_roi_button = self.button("Reset box", self.reset_roi, roi_buttons)
        self.confirm_roi = QCheckBox("I confirmed the red box surrounds the scoreboard")
        self.confirm_roi.toggled.connect(self.roi_confirmation_changed)
        controls.addWidget(self.confirm_roi)
        buffer_row = QHBoxLayout()
        controls.addLayout(buffer_row)
        buffer_row.addWidget(QLabel("Buffer before (s)"))
        self.buffer_before = self.buffer_spin()
        buffer_row.addWidget(self.buffer_before)
        buffer_row.addWidget(QLabel("Buffer after (s)"))
        self.buffer_after = self.buffer_spin()
        buffer_row.addWidget(self.buffer_after)
        self.analyze_button = self.button("Analyze game", self.analyze, controls)
        controls.addWidget(
            QLabel("Analysis is optional: you can select the clip manually below.")
        )
        self.roi_changed()

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right = QWidget()
        right_scroll.setWidget(right)
        review = QVBoxLayout(right)
        splitter.addWidget(right_scroll)
        splitter.setSizes([480, 650])
        review.addWidget(QLabel("3. Play and review the entire video"))
        self.video = QVideoWidget()
        self.video.setMinimumSize(320, 180)
        self.player.setVideoOutput(self.video)
        review.addWidget(self.video, 1)
        playback = QHBoxLayout()
        review.addLayout(playback)
        self.play_button = self.button("Play / pause", self.toggle_play, playback)
        self.seek = QSlider(Qt.Horizontal)
        self.seek.sliderMoved.connect(self.player.setPosition)
        self.seek.actionTriggered.connect(
            lambda _: (
                self.player.setPosition(self.seek.sliderPosition())
                if not self.seek.isSliderDown()
                else None
            )
        )
        playback.addWidget(self.seek, 1)
        self.position_label = QLabel("00:00 / 00:00")
        playback.addWidget(self.position_label)
        self.mute_button = QPushButton("Mute")
        self.mute_button.setCheckable(True)
        self.mute_button.toggled.connect(self.toggle_mute)
        playback.addWidget(self.mute_button)
        step_row = QHBoxLayout()
        review.addLayout(step_row)
        self.step_buttons = []
        for delta in STEP_DELTAS:
            label = f"{delta:+d}s"
            btn = self.button(
                label,
                lambda _checked=False, d=delta: self.step_position(d),
                step_row,
            )
            self.step_buttons.append(btn)
        self.detected = QLabel("Detected puck drop / final horn: not analyzed")
        self.detected.setWordWrap(True)
        review.addWidget(self.detected)
        self.events_view = QPlainTextEdit()
        self.events_view.setReadOnly(True)
        self.events_view.setMaximumHeight(90)
        self.events_view.setPlaceholderText(
            "Timeline events appear here after analysis."
        )
        review.addWidget(self.events_view)
        form = QFormLayout()
        review.addLayout(form)
        self.start = self.time_spin()
        self.end = self.time_spin()
        form.addRow("Clip in (seconds)", self.start)
        form.addRow("Clip out (seconds)", self.end)
        inout = QHBoxLayout()
        review.addLayout(inout)
        self.set_in_button = self.button(
            "Set in to playhead", lambda: self.set_boundary(self.start), inout
        )
        self.set_out_button = self.button(
            "Set out to playhead", lambda: self.set_boundary(self.end), inout
        )
        self.jump_in_button = self.button(
            "Jump to in", lambda: self.jump(self.start), inout
        )
        self.jump_out_button = self.button(
            "Jump to out", lambda: self.jump(self.end), inout
        )
        previews = QHBoxLayout()
        review.addLayout(previews)
        self.in_preview = QLabel("In preview")
        self.out_preview = QLabel("Out preview")
        for label in (self.in_preview, self.out_preview):
            label.setAlignment(Qt.AlignCenter)
            label.setMinimumSize(150, 85)
            previews.addWidget(label, 1)
        self.preview_button = self.button(
            "Refresh boundary previews", self.preview, review
        )
        review.addWidget(
            QLabel(
                "4. Export: fast copy may move cuts to nearby keyframes. "
                "Re-encoding gives more precise cuts."
            )
        )
        self.export_mode = QComboBox()
        for label, _, _, _ in EXPORT_MODES:
            self.export_mode.addItem(label)
        review.addWidget(self.export_mode)
        output = QHBoxLayout()
        review.addLayout(output)
        self.output = QLineEdit()
        self.output.setPlaceholderText("Choose a new output file")
        output.addWidget(self.output)
        self.browse_button = self.button("Browse", self.browse_output, output)
        self.export_button = self.button("Review and export", self.export, review)
        self.status = QLabel("Choose video files to begin.")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        bottom = QHBoxLayout()
        root.addLayout(bottom)
        self.progress = QProgressBar()
        bottom.addWidget(self.progress, 1)
        self.cancel = QPushButton("Cancel")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.cancel_work)
        bottom.addWidget(self.cancel)

        self._source_widgets = [
            self.capture_button,
            self.reset_roi_button,
            self.play_button,
            self.seek,
            self.mute_button,
            *self.step_buttons,
            self.start,
            self.end,
            self.set_in_button,
            self.set_out_button,
            self.jump_in_button,
            self.jump_out_button,
            self.preview_button,
            self.export_mode,
            self.output,
            self.browse_button,
            self.export_button,
        ]

    def time_spin(self):
        spin = QDoubleSpinBox()
        spin.setDecimals(2)
        spin.setRange(0, 0)
        spin.setSingleStep(1)
        spin.setSuffix(" s")
        return spin

    def buffer_spin(self):
        spin = QDoubleSpinBox()
        spin.setDecimals(1)
        spin.setRange(0.0, 120.0)
        spin.setSingleStep(1.0)
        spin.setValue(15.0)
        spin.setSuffix(" s")
        return spin

    def update_controls_enabled(self):
        has_source = self.source is not None
        for widget in self._source_widgets:
            widget.setEnabled(has_source)
        self.analyze_button.setEnabled(has_source and self.roi_confirmed)

    def export_mode_flags(self):
        index = self.export_mode.currentIndex()
        _, reencode, hevc, description = EXPORT_MODES[index]
        return reencode, hevc, description

    def busy(self, operation, success, cancellable=False, kind=None):
        if self.worker is not None:
            return
        self._active_operation = kind
        self.splitter.setEnabled(False)
        self.cancel.setEnabled(cancellable)
        self.status.setText(
            "Working..."
            if cancellable
            else "Working... Please wait; this operation cannot be cancelled."
        )
        self.progress.setRange(0, 0)
        worker = Worker(operation)
        self.worker = worker
        worker.progress.connect(self.report_progress)
        worker.succeeded.connect(success)
        worker.failed.connect(self.work_failed)
        worker.cancelled.connect(self.work_cancelled)
        worker.finished.connect(self.work_finished)
        worker.start()

    def report_progress(self, text, percent):
        self.status.setText(text)
        self.progress.setRange(0, 100)
        self.progress.setValue(percent)

    def work_failed(self, message):
        if self._active_operation == "analyze":
            self.detected.setText("Analysis failed. Select boundaries manually.")
        self.status.setText(
            "Could not complete the operation. Manual review remains available "
            "if a video is prepared."
        )
        QMessageBox.warning(self, "Hockey Trimmer", message)

    def work_cancelled(self):
        if self._active_operation == "analyze":
            self.detected.setText("Analysis cancelled. Select boundaries manually.")
            self.status.setText("Analysis cancelled. Manual review is available.")
        else:
            self.status.setText("Operation cancelled.")

    def work_finished(self):
        self._active_operation = None
        self.splitter.setEnabled(True)
        self.cancel.setEnabled(False)
        self.progress.setRange(0, 100)
        self.worker.deleteLater()
        self.worker = None

    def cancel_work(self):
        if self.worker:
            self.worker.stop_requested.set()
            self.status.setText("Cancelling operation...")

    def _cleanup_owned_temp_source(self):
        if self._owned_temp_source:
            try:
                os.unlink(self._owned_temp_source)
            except OSError:
                pass
            self._owned_temp_source = None

    def reset_source(self):
        self.player.stop()
        self.player.setSource(QUrl())
        self._cleanup_owned_temp_source()
        self.source = None
        self.duration = 0.0
        self.detected.setText("Detected puck drop / final horn: not analyzed")
        self.events_view.clear()
        self.confirm_roi.setChecked(False)
        self.roi_image.image = None
        self.roi_image.origin = None
        self.roi_image.drag_current = None
        self.roi_image.update()
        self.start.setMaximum(0)
        self.end.setMaximum(0)
        self.seek.setMaximum(0)
        self.seek.setValue(0)
        self.position_label.setText("00:00 / 00:00")
        self.output.clear()
        self.in_preview.setText("In preview")
        self.out_preview.setText("Out preview")
        self.update_controls_enabled()

    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Select game files")
        if files:
            self.reset_source()
            self.parts.addItems(files)

    def remove_file(self):
        row = self.parts.currentRow()
        if row >= 0:
            self.reset_source()
            self.parts.takeItem(row)

    def move_file(self, direction):
        row = self.parts.currentRow()
        new = row + direction
        if row >= 0 and 0 <= new < self.parts.count():
            self.reset_source()
            self.parts.insertItem(new, self.parts.takeItem(row))
            self.parts.setCurrentRow(new)

    def prepare(self):
        missing = check_dependencies()
        if missing:
            QMessageBox.warning(
                self,
                "FFmpeg needed",
                "Install FFmpeg using: sudo apt install ffmpeg",
            )
            return
        paths = [self.parts.item(i).text() for i in range(self.parts.count())]
        if not paths:
            QMessageBox.warning(
                self, "Choose files", "Add at least one video file first."
            )
            return
        self.reset_source()
        concat_dir = choose_concat_dir(paths, self.temp.name)
        self.busy(
            lambda worker: prepare_video(
                paths, concat_dir, cancel_event=worker.stop_requested
            ),
            self.prepared,
            cancellable=True,
            kind="prepare",
        )

    def prepared(self, result):
        self.source, info = result
        inputs = [self.parts.item(i).text() for i in range(self.parts.count())]
        self._owned_temp_source = self.source if self.source not in inputs else None
        self.duration = info.duration
        maximum = int(self.duration * 100) / 100
        self.start.setMaximum(maximum)
        self.end.setMaximum(maximum)
        self.end.setValue(maximum)
        self.seek.setMaximum(int(self.duration * 1000))
        self.position_label.setText(f"00:00 / {format_seconds(self.duration)}")
        self.player.setSource(QUrl.fromLocalFile(os.path.abspath(self.source)))
        first = Path(self.parts.item(0).text())
        suggested = first.with_name(first.stem + "_trimmed" + first.suffix)
        self.output.setText(str(suggested))
        self.update_controls_enabled()
        self.status.setText(
            "Video ready. Seek to the scoreboard or choose manual boundaries."
        )

    def preset_changed(self, preset):
        self.roi_image.roi = ScoreboardDetector.PRESETS[preset]["full_roi"]
        self.roi_image.update()
        self.roi_changed()
        self.ocr_help.setText(
            "Optional Tesseract OCR is not installed. For additional generic "
            "scoreboard recognition, install tesseract-ocr with apt."
            if preset != "blackbear" and not shutil.which("tesseract")
            else ""
        )

    def reset_roi(self):
        preset = self.preset.currentText()
        self.roi_image.roi = ScoreboardDetector.PRESETS[preset]["full_roi"]
        self.roi_image.update()
        self.roi_changed()

    def roi_changed(self):
        self.confirm_roi.setChecked(False)
        self.roi_confirmed = False
        self.roi_label.setText(
            f"Preset: {self.preset.currentText()} | Scoreboard box: "
            + ", ".join(f"{value:.3f}" for value in self.roi_image.roi)
        )
        self.update_controls_enabled()

    def roi_confirmation_changed(self, checked):
        if checked and self.roi_image.image is None:
            self.confirm_roi.setChecked(False)
            QMessageBox.warning(
                self,
                "Capture a frame",
                "Capture a visible scoreboard before confirming.",
            )
        else:
            self.roi_confirmed = checked
            self.update_controls_enabled()

    def capture_roi(self):
        if not self.source:
            QMessageBox.warning(self, "Prepare video", "Prepare a video first.")
            return
        timestamp = min(self.player.position() / 1000, max(0, self.duration - 0.1))

        def capture(worker):
            frame = extract_frame_at_timestamp(self.source, timestamp)
            if frame is None:
                raise RuntimeError(
                    "Could not extract this frame. Try another position."
                )
            return frame

        def captured(frame):
            self.roi_image.set_image(frame)
            self.roi_changed()
            self.status.setText("Check the red box and drag to adjust it if needed.")

        self.busy(capture, captured, kind="capture")

    def analyze(self):
        if not self.source or not self.roi_confirmed:
            QMessageBox.warning(
                self,
                "Confirm scoreboard",
                "Prepare the video and confirm the scoreboard box first.",
            )
            return
        source, preset, roi, duration = (
            self.source,
            self.preset.currentText(),
            self.roi_image.roi,
            self.duration,
        )
        buffer_before = self.buffer_before.value()
        buffer_after = self.buffer_after.value()
        self.detected.setText("Detected puck drop / final horn: analyzing")
        self.events_view.clear()

        def run(worker):
            def observe(observation):
                if worker.stop_requested.is_set():
                    raise Cancelled()
                phase = observation.phase.replace("_", " ")
                timestamp_text = format_seconds(observation.timestamp)
                percent = analysis_progress_percent(
                    observation.phase, observation.timestamp, duration
                )
                worker.progress.emit(
                    f"Analyzing: {phase} at {timestamp_text}",
                    percent,
                )

            return analyze_video(
                source,
                buffer_before=buffer_before,
                buffer_after=buffer_after,
                preset=preset,
                custom_roi=roi,
                observer=observe,
            )

        self.busy(run, self.analyzed, cancellable=True, kind="analyze")

    def analyzed(self, boundaries):
        if boundaries.events:
            lines = [
                f"[{ev.timestamp_formatted}] {ev.description}"
                for ev in boundaries.events
            ]
            self.events_view.setPlainText("\n".join(lines))
        else:
            self.events_view.setPlainText("No timeline events recorded.")
        if boundaries.game_found:
            self.start.setValue(boundaries.cut_start_time)
            self.end.setValue(boundaries.cut_end_time)
            self.detected.setText(
                "Detected puck drop: "
                + format_seconds(boundaries.puck_drop_time)
                + " | final horn: "
                + format_seconds(boundaries.final_horn_time)
            )
            self.status.setText(
                "Review and adjust the suggested boundaries before export."
            )
        else:
            self.detected.setText(
                "No complete game detected. Select both boundaries manually."
            )
            self.status.setText(
                "Automatic detection did not find a complete game. Use manual review."
            )

    def toggle_play(self):
        if not self.source:
            return
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def toggle_mute(self, muted):
        self.audio.setMuted(muted)
        self.mute_button.setText("Unmute" if muted else "Mute")

    def step_position(self, delta_seconds):
        if not self.source:
            return
        max_ms = int(self.duration * 1000)
        target = max(0, min(max_ms, self.player.position() + int(delta_seconds * 1000)))
        self.player.setPosition(target)

    def player_error(self, error, message):
        if message:
            self.status.setText("Playback error: " + message)

    def position_changed(self, position):
        if not self.seek.isSliderDown():
            self.seek.setValue(position)
        self.position_label.setText(
            f"{format_seconds(position / 1000)} / {format_seconds(self.duration)}"
        )

    def set_boundary(self, spin):
        spin.setValue(self.player.position() / 1000)

    def jump(self, spin):
        self.player.setPosition(int(spin.value() * 1000))

    def preview(self):
        if not self.source:
            QMessageBox.warning(self, "Prepare video", "Prepare a video first.")
            return
        times = [self.start.value(), self.end.value()]

        def capture(worker):
            return [
                extract_frame_at_timestamp(
                    self.source, min(t, max(0, self.duration - 0.1))
                )
                for t in times
            ]

        def show(frames):
            for label, frame in zip((self.in_preview, self.out_preview), frames):
                if frame is None:
                    label.setText("Preview unavailable")
                else:
                    label.setPixmap(
                        image_pixmap(frame).scaled(
                            300,
                            160,
                            Qt.KeepAspectRatio,
                            Qt.SmoothTransformation,
                        )
                    )
            self.status.setText(
                "Previews are not saved. Adjust boundaries and refresh as needed."
            )

        self.busy(capture, show, kind="preview")

    def browse_output(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Choose a new output",
            self.output.text(),
            "Video (*.mp4 *.mkv *.mov)",
            options=QFileDialog.DontConfirmOverwrite,
        )
        if path:
            if not Path(path).suffix:
                default_ext = (
                    Path(self.source).suffix if self.source else ""
                ) or ".mp4"
                path += default_ext
            self.output.setText(path)

    def export(self):
        if not self.source:
            QMessageBox.warning(
                self, "Prepare video", "Prepare a video before exporting."
            )
            return
        output = self.output.text().strip()
        start, end = self.start.value(), self.end.value()
        if not output or not Path(output).suffix:
            QMessageBox.warning(
                self,
                "Output needed",
                "Choose a new output filename with a video extension.",
            )
            return
        if os.path.lexists(output):
            QMessageBox.warning(
                self,
                "Output exists",
                "Choose a new filename; existing files are never overwritten.",
            )
            return
        if not 0 <= start < end <= self.duration:
            QMessageBox.warning(
                self,
                "Invalid boundaries",
                "Choose an end after the start within the video.",
            )
            return
        reencode, hevc, mode = self.export_mode_flags()
        window_text = f"{format_seconds(start)} to {format_seconds(end)}"
        answer = QMessageBox.question(
            self,
            "Confirm export",
            f"Export {window_text} using {mode}?\n\n{output}",
        )
        if answer != QMessageBox.Yes:
            return
        self.player.pause()
        self.busy(
            lambda worker: export_video(
                self.source,
                output,
                start,
                end,
                reencode,
                hevc=hevc,
                cancel_event=worker.stop_requested,
            ),
            lambda _: self.exported(output),
            cancellable=True,
            kind="export",
        )

    def exported(self, output):
        self.status.setText("Export complete: " + output)
        QMessageBox.information(self, "Export complete", "Saved to:\n" + output)

    def closeEvent(self, event):
        if self.worker is not None:
            answer = QMessageBox.question(
                self,
                "Operation in progress",
                "Cancel the current operation and quit?",
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self.worker.stop_requested.set()
            self.worker.wait(5000)
        self.player.stop()
        self.player.setSource(QUrl())
        self._cleanup_owned_temp_source()
        self.temp.cleanup()
        event.accept()


def run_smoke_test(window, video_path=None):
    """Verify bundled templates and, when given a video, media tools and playback."""
    matcher = OverlayTemplateMatcher()
    if not matcher.has_period_templates or not matcher.has_digit_templates:
        print(
            "Smoke test failed: Blackbear OCR templates failed to load.",
            file=sys.stderr,
        )
        return 1
    if video_path is None:
        return 0
    info = probe_video(video_path)
    if info.duration <= 0:
        print(
            f"Smoke test failed: ffprobe returned invalid duration {info.duration}.",
            file=sys.stderr,
        )
        return 1
    frame = extract_frame_at_timestamp(video_path, min(0.1, info.duration / 2))
    if frame is None:
        print(
            "Smoke test failed: ffmpeg could not extract a frame.",
            file=sys.stderr,
        )
        return 1
    window.parts.addItem(video_path)
    window.prepared((video_path, info))
    loop = QEventLoop()
    decoded = []

    def on_frame(video_frame):
        if video_frame.isValid():
            decoded.append(video_frame)
            loop.quit()

    window.video.videoSink().videoFrameChanged.connect(on_frame)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(10000)
    window.player.play()
    loop.exec()
    timer.stop()
    window.player.stop()
    if not decoded:
        print(
            "Smoke test failed: QMediaPlayer did not decode a video frame: "
            + window.player.errorString(),
            file=sys.stderr,
        )
        return 1
    return 0


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    screen = app.primaryScreen()
    smoke_test = "--smoke-test" in sys.argv
    if smoke_test:
        idx = sys.argv.index("--smoke-test")
        smoke_video = (
            sys.argv[idx + 1]
            if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("-")
            else None
        )
        window.show()
        code = run_smoke_test(window, smoke_video)
        window.close()
        return code
    if screen and (
        screen.availableGeometry().width() < 1150
        or screen.availableGeometry().height() < 650
    ):
        QMessageBox.information(
            window,
            "Display space",
            "For the best experience use at least a 1280x720 display and increase "
            "the window or display size. Scroll if needed.",
        )
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
