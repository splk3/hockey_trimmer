"""A guided desktop workflow for reviewing and trimming one hockey game."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from PySide6.QtCore import QPoint, QRect, Qt, QThread, QTimer, QUrl, Signal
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
    export_video,
    prepare_video,
)
from .trimmer import extract_frame_at_timestamp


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
        except Cancelled:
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
        self.roi = (0.045, 0.020, 0.255, 0.140)
        self.origin = None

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

    def mousePressEvent(self, event):
        if self.image is not None and self.image_rect().contains(
            event.position().toPoint()
        ):
            self.origin = event.position().toPoint()

    def mouseReleaseEvent(self, event):
        if self.origin is None:
            return
        rect = self.image_rect()
        point = event.position().toPoint()
        x = max(rect.left(), min(rect.right(), point.x()))
        y = max(rect.top(), min(rect.bottom(), point.y()))
        selection = QRect(self.origin, QPoint(x, y)).normalized()
        self.origin = None
        if selection.width() < 5 or selection.height() < 5:
            return
        self.roi = (
            (selection.left() - rect.left()) / rect.width(),
            (selection.top() - rect.top()) / rect.height(),
            (selection.right() - rect.left()) / rect.width(),
            (selection.bottom() - rect.top()) / rect.height(),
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
        self.resize(1150, 650)
        self.temp = tempfile.TemporaryDirectory(prefix="hockey-trimmer-")
        self.worker = None
        self.source = None
        self.duration = 0.0
        self.roi_confirmed = False
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.build_ui()
        self.player.positionChanged.connect(self.position_changed)
        self.player.errorOccurred.connect(self.player_error)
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
                "Capture a visible scoreboard, then drag a box or focus it and use "
                "arrow keys to move it. Shift + arrows resize its right and bottom edges."
            )
        )
        self.roi_image = RoiImage()
        self.roi_image.changed.connect(self.roi_changed)
        controls.addWidget(self.roi_image, 1)
        self.button("Capture current frame", self.capture_roi, controls)
        self.confirm_roi = QCheckBox("I confirmed the red box surrounds the scoreboard")
        self.confirm_roi.toggled.connect(self.roi_confirmation_changed)
        controls.addWidget(self.confirm_roi)
        self.button("Analyze game", self.analyze, controls)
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
        self.button("Play / pause", self.toggle_play, playback)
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
        self.detected = QLabel("Detected puck drop / final horn: not analyzed")
        self.detected.setWordWrap(True)
        review.addWidget(self.detected)
        form = QFormLayout()
        review.addLayout(form)
        self.start = self.time_spin()
        self.end = self.time_spin()
        form.addRow("Clip in (seconds)", self.start)
        form.addRow("Clip out (seconds)", self.end)
        inout = QHBoxLayout()
        review.addLayout(inout)
        self.button("Set in to playhead", lambda: self.set_boundary(self.start), inout)
        self.button("Set out to playhead", lambda: self.set_boundary(self.end), inout)
        self.button("Jump to in", lambda: self.jump(self.start), inout)
        self.button("Jump to out", lambda: self.jump(self.end), inout)
        previews = QHBoxLayout()
        review.addLayout(previews)
        self.in_preview = QLabel("In preview")
        self.out_preview = QLabel("Out preview")
        for label in (self.in_preview, self.out_preview):
            label.setAlignment(Qt.AlignCenter)
            label.setMinimumSize(150, 85)
            previews.addWidget(label, 1)
        self.button("Refresh boundary previews", self.preview, review)
        review.addWidget(
            QLabel(
                "4. Export: fast copy may move cuts to nearby keyframes. "
                "Re-encoding is slower but gives more precise cuts."
            )
        )
        self.reencode = QCheckBox("Re-encode for more precise cuts")
        review.addWidget(self.reencode)
        output = QHBoxLayout()
        review.addLayout(output)
        self.output = QLineEdit()
        self.output.setPlaceholderText("Choose a new output file")
        output.addWidget(self.output)
        self.button("Browse", self.browse_output, output)
        self.button("Review and export", self.export, review)
        self.status = QLabel("Choose video files to begin.")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        bottom = QHBoxLayout()
        root.addLayout(bottom)
        self.progress = QProgressBar()
        bottom.addWidget(self.progress, 1)
        self.cancel = QPushButton("Cancel analysis")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.cancel_work)
        bottom.addWidget(self.cancel)

    def time_spin(self):
        spin = QDoubleSpinBox()
        spin.setDecimals(2)
        spin.setRange(0, 0)
        spin.setSingleStep(1)
        spin.setSuffix(" s")
        return spin

    def busy(self, operation, success, cancellable=False):
        if self.worker is not None:
            return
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
        worker.cancelled.connect(self.analysis_cancelled)
        worker.finished.connect(self.work_finished)
        worker.start()

    def report_progress(self, text, percent):
        self.status.setText(text)
        self.progress.setRange(0, 100)
        self.progress.setValue(percent)

    def work_failed(self, message):
        if self.detected.text() == "Detected puck drop / final horn: analyzing":
            self.detected.setText("Analysis failed. Select boundaries manually.")
        self.status.setText(
            "Could not complete the operation. Manual review remains available if a video is prepared."
        )
        QMessageBox.warning(self, "Hockey Trimmer", message)

    def analysis_cancelled(self):
        self.detected.setText("Analysis cancelled. Select boundaries manually.")
        self.status.setText("Analysis cancelled. Manual review is available.")

    def work_finished(self):
        self.splitter.setEnabled(True)
        self.cancel.setEnabled(False)
        self.progress.setRange(0, 100)
        self.worker.deleteLater()
        self.worker = None

    def cancel_work(self):
        if self.worker:
            self.worker.stop_requested.set()
            self.status.setText("Cancelling after the current frame...")

    def reset_source(self):
        self.player.stop()
        self.player.setSource(QUrl())
        self.source = None
        self.duration = 0
        self.detected.setText("Detected puck drop / final horn: not analyzed")
        self.confirm_roi.setChecked(False)
        self.roi_image.image = None
        self.roi_image.update()
        self.start.setMaximum(0)
        self.end.setMaximum(0)
        self.seek.setMaximum(0)
        self.in_preview.clear()
        self.out_preview.clear()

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
        self.busy(lambda worker: prepare_video(paths, self.temp.name), self.prepared)

    def prepared(self, result):
        self.source, info = result
        self.duration = info.duration
        maximum = int(self.duration * 100) / 100
        self.start.setMaximum(maximum)
        self.end.setMaximum(maximum)
        self.end.setValue(maximum)
        self.seek.setMaximum(int(self.duration * 1000))
        self.player.setSource(QUrl.fromLocalFile(os.path.abspath(self.source)))
        first = Path(self.parts.item(0).text())
        suggested = first.with_name(first.stem + "_trimmed" + first.suffix)
        self.output.setText(str(suggested))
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

    def roi_changed(self):
        self.confirm_roi.setChecked(False)
        self.roi_confirmed = False
        self.roi_label.setText(
            f"Preset: {self.preset.currentText()} | Scoreboard box: "
            + ", ".join(f"{value:.3f}" for value in self.roi_image.roi)
        )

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

        self.busy(capture, captured)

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
        self.detected.setText("Detected puck drop / final horn: analyzing")

        def run(worker):
            def observe(observation):
                if worker.stop_requested.is_set():
                    raise Cancelled()
                worker.progress.emit(
                    f"Analyzing: {observation.phase.replace('_', ' ')} at {format_seconds(observation.timestamp)}",
                    min(100, int(observation.timestamp / duration * 100)),
                )

            return analyze_video(
                source, preset=preset, custom_roi=roi, observer=observe
            )

        self.busy(run, self.analyzed, cancellable=True)

    def analyzed(self, boundaries):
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

        self.busy(capture, show)

    def browse_output(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Choose a new output",
            self.output.text(),
            "Video (*.mp4 *.mkv *.mov)",
        )
        if path:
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
        mode = (
            "re-encode for precision"
            if self.reencode.isChecked()
            else "fast copy (cuts may move to keyframes)"
        )
        answer = QMessageBox.question(
            self,
            "Confirm export",
            f"Export {format_seconds(start)} to {format_seconds(end)} using {mode}?\n\n{output}",
        )
        if answer != QMessageBox.Yes:
            return
        self.player.pause()
        reencode = self.reencode.isChecked()
        self.busy(
            lambda worker: export_video(self.source, output, start, end, reencode),
            lambda _: self.exported(output),
        )

    def exported(self, output):
        self.status.setText("Export complete: " + output)
        QMessageBox.information(self, "Export complete", "Saved to:\n" + output)

    def closeEvent(self, event):
        if self.worker is not None:
            QMessageBox.information(
                self,
                "Work in progress",
                "Wait for the current operation to finish before closing.",
            )
            event.ignore()
            return
        self.player.stop()
        self.player.setSource(QUrl())
        self.temp.cleanup()
        event.accept()


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    screen = app.primaryScreen()
    smoke_test = "--smoke-test" in sys.argv
    if (
        not smoke_test
        and screen
        and (
            screen.availableGeometry().width() < 1150
            or screen.availableGeometry().height() < 650
        )
    ):
        QMessageBox.information(
            window,
            "Display space",
            "For the best experience use at least a 1280x720 display and increase "
            "the window or display size. Scroll if needed.",
        )
    window.show()
    if smoke_test:
        QTimer.singleShot(1000, app.quit)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
