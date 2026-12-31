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
        mid = QPoint(rect.x() + rect.width() // 3, rect.y() + rect.height() // 3)
        end = QPoint(rect.x() + rect.width() // 2, rect.y() + rect.height() // 2)
        QTest.mousePress(image, Qt.LeftButton, pos=start)
        QTest.mouseMove(image, pos=mid)
        self.assertEqual(image.drag_current, mid)
        QTest.mouseRelease(image, Qt.LeftButton, pos=end)
        self.assertIsNone(image.drag_current)
        for actual, expected in zip(image.roi, (0.1, 0.1, 0.5, 0.5)):
            self.assertAlmostEqual(actual, expected, delta=0.01)
        self.assertFalse(self.window.roi_confirmed)

    def test_right_click_ignored_and_reset_box_restores_preset(self):
        from PIL import Image
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest

        image = self.window.roi_image
        image.resize(400, 200)
        image.set_image(Image.new("RGB", (400, 200)))
        original = image.roi
        QTest.mousePress(image, Qt.RightButton, pos=QPoint(20, 20))
        QTest.mouseRelease(image, Qt.RightButton, pos=QPoint(120, 120))
        self.assertEqual(image.roi, original)
        image.roi = (0.2, 0.2, 0.4, 0.4)
        self.window.confirm_roi.setChecked(True)
        self.window.reset_roi()
        self.assertEqual(image.roi, original)
        self.assertFalse(self.window.roi_confirmed)

    def test_progressive_enablement_and_reset_source_cleanup(self):
        from hockey_trimmer.trimmer import VideoInfo

        self.assertFalse(self.window.export_button.isEnabled())
        self.assertFalse(self.window.analyze_button.isEnabled())
        self.assertFalse(self.window.play_button.isEnabled())
        with tempfile.TemporaryDirectory() as directory:
            input_file = Path(directory) / "part1.mp4"
            temp_concat = Path(directory) / ".hockey-trimmer-concat-test.tmp.mkv"
            input_file.touch()
            temp_concat.touch()
            self.window.parts.addItem(str(input_file))
            self.window.prepared(
                (
                    str(temp_concat),
                    VideoInfo(str(temp_concat), 90, 1280, 720, 30, "h264", "aac"),
                )
            )
            self.assertTrue(self.window.export_button.isEnabled())
            self.assertTrue(self.window.play_button.isEnabled())
            self.assertFalse(self.window.analyze_button.isEnabled())
            self.window.events_view.setPlainText("old event")
            self.window.in_preview.setText("")
            self.window.reset_source()
            self.assertFalse(temp_concat.exists())
            self.assertEqual(self.window.position_label.text(), "00:00 / 00:00")
            self.assertEqual(self.window.output.text(), "")
            self.assertEqual(self.window.events_view.toPlainText(), "")
            self.assertEqual(self.window.in_preview.text(), "In preview")
            self.assertEqual(self.window.out_preview.text(), "Out preview")
            self.assertFalse(self.window.export_button.isEnabled())

    def test_step_seek_and_mute_controls(self):
        from hockey_trimmer.trimmer import VideoInfo

        self.window.parts.addItem("/tmp/game.mp4")
        self.window.prepared(
            (
                "/tmp/game.mp4",
                VideoInfo("/tmp/game.mp4", 60, 1280, 720, 30, "h264", "aac"),
            )
        )
        with (
            patch.object(self.window.player, "position", return_value=10000),
            patch.object(self.window.player, "setPosition") as set_pos,
        ):
            self.window.step_position(5)
            set_pos.assert_called_with(15000)
            self.window.step_position(-15)
            set_pos.assert_called_with(0)
        self.window.mute_button.setChecked(True)
        self.assertTrue(self.window.audio.isMuted())
        self.assertEqual(self.window.mute_button.text(), "Unmute")
        self.window.mute_button.setChecked(False)
        self.assertFalse(self.window.audio.isMuted())
        self.assertEqual(self.window.mute_button.text(), "Mute")

    def test_analyze_forwards_buffers_displays_events_and_progress(self):
        from PIL import Image
        from hockey_trimmer.gui import analysis_progress_percent
        from hockey_trimmer.timeline import GameBoundaries, TimelineEvent
        from hockey_trimmer.trimmer import VideoInfo

        self.assertLessEqual(
            analysis_progress_percent("scan", 90, 100),
            analysis_progress_percent("refine_start", 5, 100),
        )
        self.assertLessEqual(
            analysis_progress_percent("refine_start", 95, 100),
            analysis_progress_percent("refine_end", 10, 100),
        )
        self.window.parts.addItem("/tmp/game.mp4")
        self.window.prepared(
            (
                "/tmp/game.mp4",
                VideoInfo("/tmp/game.mp4", 200, 1280, 720, 30, "h264", "aac"),
            )
        )
        self.window.roi_image.set_image(Image.new("RGB", (320, 180)))
        self.window.confirm_roi.setChecked(True)
        self.window.buffer_before.setValue(20.0)
        self.window.buffer_after.setValue(25.0)
        self.assertTrue(self.window.analyze_button.isEnabled())

        boundaries = GameBoundaries(
            game_found=True,
            puck_drop_time=30.0,
            final_horn_time=150.0,
            cut_start_time=10.0,
            cut_end_time=175.0,
            events=[TimelineEvent(30.0, "Period 1 started")],
        )
        captured = {}

        def fake_busy(op, success, cancellable=False, kind=None):
            captured["cancellable"] = cancellable
            captured["kind"] = kind
            worker = type("W", (), {"stop_requested": __import__("threading").Event()})
            success(op(worker))

        with (
            patch.object(self.window, "busy", side_effect=fake_busy),
            patch(
                "hockey_trimmer.gui.analyze_video", return_value=boundaries
            ) as mock_analyze,
        ):
            self.window.analyze()
        self.assertTrue(captured["cancellable"])
        self.assertEqual(captured["kind"], "analyze")
        self.assertEqual(mock_analyze.call_args.kwargs["buffer_before"], 20.0)
        self.assertEqual(mock_analyze.call_args.kwargs["buffer_after"], 25.0)
        self.assertEqual(self.window.start.value(), 10.0)
        self.assertEqual(self.window.end.value(), 175.0)
        self.assertIn("Period 1 started", self.window.events_view.toPlainText())

    def test_export_forwards_selected_mode_and_validates(self):
        from PySide6.QtWidgets import QMessageBox
        from hockey_trimmer.trimmer import VideoInfo

        with tempfile.TemporaryDirectory() as directory:
            target = str(Path(directory) / "out.mp4")
            self.window.parts.addItem("/tmp/game.mp4")
            self.window.prepared(
                (
                    "/tmp/game.mp4",
                    VideoInfo("/tmp/game.mp4", 100, 1280, 720, 30, "h264", "aac"),
                )
            )
            self.window.output.setText(target)
            self.window.start.setValue(5)
            self.window.end.setValue(50)
            for idx, (exp_reencode, exp_hevc) in enumerate(
                ((False, False), (True, False), (False, True))
            ):
                self.window.export_mode.setCurrentIndex(idx)
                with (
                    patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
                    patch.object(QMessageBox, "information"),
                    patch.object(
                        self.window,
                        "busy",
                        side_effect=lambda op, ok, cancellable=False, kind=None: ok(
                            op(
                                type(
                                    "W",
                                    (),
                                    {"stop_requested": __import__("threading").Event()},
                                )
                            )
                        ),
                    ),
                    patch("hockey_trimmer.gui.export_video") as mock_export,
                ):
                    self.window.export()
                self.assertEqual(mock_export.call_args.args[4], exp_reencode)
                self.assertEqual(mock_export.call_args.kwargs["hevc"], exp_hevc)

    def test_smoke_test_checks_templates(self):
        from hockey_trimmer.gui import run_smoke_test

        self.assertEqual(run_smoke_test(self.window), 0)
        with patch("hockey_trimmer.gui.OverlayTemplateMatcher") as mock_matcher:
            mock_matcher.return_value.has_period_templates = False
            mock_matcher.return_value.has_digit_templates = True
            self.assertEqual(run_smoke_test(self.window), 1)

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
