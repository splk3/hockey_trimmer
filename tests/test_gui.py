import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAS_QT = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(HAS_QT, "PySide6 is not installed")
class TestDesktopWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from hockey_trimmer.gui import MainWindow

        with patch("hockey_trimmer.gui.check_dependencies", return_value=[]):
            self.window = MainWindow()
        self.addCleanup(self.window.close)

    def test_preset_change_resets_scoreboard_confirmation(self):
        self.window.roi_confirmed = True
        self.window.preset.setCurrentText("top_left")
        self.assertFalse(self.window.roi_confirmed)
        self.assertEqual(self.window.roi_image.roi, (0.02, 0.02, 0.30, 0.22))

    def test_manual_review_is_available_without_detection(self):
        from hockey_trimmer.trimmer import VideoInfo

        self.window.parts.addItem("/tmp/game.mp4")
        self.window.prepared(
            (
                "/tmp/game.mp4",
                VideoInfo("/tmp/game.mp4", 100, 1280, 720, 30, "h264", "aac"),
            )
        )
        self.window.start.setValue(12)
        self.window.end.setValue(85)
        self.assertEqual(self.window.start.value(), 12)
        self.assertEqual(self.window.end.value(), 85)
        self.assertIn("game_trimmed.mp4", self.window.output.text())

    def test_dragging_scoreboard_box_updates_normalized_coordinates(self):
        from PIL import Image
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest

        image = self.window.roi_image
        image.resize(400, 200)
        image.set_image(Image.new("RGB", (400, 200)))
        rect = image.image_rect()
        start = QPoint(rect.x() + rect.width() // 10, rect.y() + rect.height() // 10)
        end = QPoint(rect.x() + rect.width() // 2, rect.y() + rect.height() // 2)
        QTest.mousePress(image, Qt.LeftButton, pos=start)
        QTest.mouseRelease(image, Qt.LeftButton, pos=end)
        for actual, expected in zip(image.roi, (0.1, 0.1, 0.5, 0.5)):
            self.assertAlmostEqual(actual, expected, delta=0.01)
        self.assertFalse(self.window.roi_confirmed)

    def test_keyboard_moves_and_resizes_scoreboard_box(self):
        from PIL import Image
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        image = self.window.roi_image
        image.set_image(Image.new("RGB", (400, 200)))
        image.roi = (0.1, 0.2, 0.5, 0.6)
        self.window.confirm_roi.setChecked(True)
        QTest.keyClick(image, Qt.Key_Right)
        self.assertAlmostEqual(image.roi[0], 0.11)
        self.assertAlmostEqual(image.roi[2], 0.51)
        self.assertFalse(self.window.roi_confirmed)
        self.assertFalse(self.window.confirm_roi.isChecked())
        self.window.confirm_roi.setChecked(True)
        QTest.keyClick(image, Qt.Key_Down, Qt.ShiftModifier)
        self.assertAlmostEqual(image.roi[1], 0.2)
        self.assertAlmostEqual(image.roi[3], 0.61)
        self.assertFalse(self.window.roi_confirmed)
        self.assertIn("0.610", self.window.roi_label.text())

    def test_keyboard_scoreboard_box_stays_within_frame(self):
        from PIL import Image
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        image = self.window.roi_image
        image.set_image(Image.new("RGB", (400, 200)))
        image.roi = (0.0, 0.0, 1.0, 1.0)
        self.window.confirm_roi.setChecked(True)
        QTest.keyClick(image, Qt.Key_Left)
        QTest.keyClick(image, Qt.Key_Right, Qt.ShiftModifier)
        self.assertEqual(image.roi, (0.0, 0.0, 1.0, 1.0))
        self.assertTrue(self.window.roi_confirmed)
        image.roi = (0.5, 0.5, 0.51, 0.51)
        QTest.keyClick(image, Qt.Key_Left, Qt.ShiftModifier)
        QTest.keyClick(image, Qt.Key_Up, Qt.ShiftModifier)
        self.assertAlmostEqual(image.roi[2] - image.roi[0], 0.01)
        self.assertAlmostEqual(image.roi[3] - image.roi[1], 0.01)
        image.roi = (0.999, 0.1, 1.0, 0.105)
        QTest.keyClick(image, Qt.Key_Left, Qt.ShiftModifier)
        self.assertEqual(image.roi, (0.999, 0.1, 1.0, 0.105))
        self.assertEqual(image.focusPolicy(), Qt.StrongFocus)

    def test_cancelled_worker_does_not_report_success(self):
        from hockey_trimmer.gui import Worker

        def operation(worker):
            worker.stop_requested.set()
            return "finished"

        worker = Worker(operation)
        results = []
        worker.succeeded.connect(lambda result: results.append(result))
        worker.cancelled.connect(lambda: results.append("cancelled"))
        worker.run()
        self.assertEqual(results, ["cancelled"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    def test_player_decodes_video_frames(self):
        from PySide6.QtCore import QEventLoop, QTimer
        from hockey_trimmer.trimmer import VideoInfo

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "game.mp4")
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=160x120:rate=10:duration=2",
                    "-c:v",
                    "libx264",
                    path,
                ],
                check=True,
            )
            self.window.parts.addItem(path)
            self.window.prepared((path, VideoInfo(path, 2, 160, 120, 10, "h264", "")))
            loop = QEventLoop()
            frames = []

            def receive(frame):
                if frame.isValid():
                    frames.append(frame)
                    loop.quit()

            self.window.video.videoSink().videoFrameChanged.connect(receive)
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(10000)
            self.window.player.play()
            loop.exec()
            timer.stop()
            self.assertTrue(frames, self.window.player.errorString())
            self.window.player.stop()
