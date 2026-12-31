import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from hockey_trimmer import gui_backend
from hockey_trimmer.trimmer import VideoInfo, external_process_env


class TestDesktopMedia(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.info = VideoInfo("source", 100, 1280, 720, 30, "h264", "aac")

    def test_external_tools_do_not_inherit_bundled_libraries(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.dict(
                os.environ,
                {
                    "LD_LIBRARY_PATH": "/bundled",
                    "LD_LIBRARY_PATH_ORIG": "/system",
                },
            ),
        ):
            env = external_process_env()
        self.assertEqual(env["LD_LIBRARY_PATH"], "/system")
        self.assertNotIn("LD_LIBRARY_PATH_ORIG", env)

    def test_external_process_env_handles_unfrozen_and_empty_orig(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertIsNone(external_process_env())
        for orig in (None, ""):
            environ = {"LD_LIBRARY_PATH": "/bundled"}
            if orig is not None:
                environ["LD_LIBRARY_PATH_ORIG"] = orig
            with (
                self.subTest(orig=orig),
                patch.object(sys, "frozen", True, create=True),
                patch.dict(os.environ, environ, clear=True),
            ):
                env = external_process_env()
            self.assertNotIn("LD_LIBRARY_PATH", env)
            self.assertNotIn("LD_LIBRARY_PATH_ORIG", env)

    @patch("hockey_trimmer.gui_backend.subprocess.run")
    def test_signature_includes_codec_parameters_and_audio(self, run):
        run.return_value.stdout = json.dumps(
            {
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 1280,
                    },
                    {"codec_type": "audio", "sample_rate": "48000"},
                    {"codec_type": "data"},
                ]
            }
        )
        signature = gui_backend.stream_signature("part.mp4")
        self.assertEqual(len(signature), 2)
        self.assertIn("h264", signature[0])
        self.assertIn("48000", signature[1])

    @patch("hockey_trimmer.gui_backend.subprocess.run")
    def test_signature_distinguishes_display_matrix_and_legacy_rotation(self, run):
        stream = {"codec_type": "video", "codec_name": "h264"}

        def signature():
            run.return_value.stdout = json.dumps({"streams": [stream]})
            return gui_backend.stream_signature("part.mp4")

        baseline = signature()
        stream["tags"] = {"rotate": "90"}
        self.assertNotEqual(baseline, signature())
        stream.pop("tags")
        stream["side_data_list"] = [
            {
                "side_data_type": "Display Matrix",
                "displaymatrix": "matrix",
                "rotation": 90,
            }
        ]
        rotated = signature()
        self.assertNotEqual(baseline, rotated)
        stream["side_data_list"][0]["displaymatrix"] = "different matrix"
        self.assertNotEqual(rotated, signature())
        stream["side_data_list"][0]["displaymatrix"] = "matrix"
        stream["side_data_list"][0]["rotation"] = 180
        self.assertNotEqual(rotated, signature())

    @patch("hockey_trimmer.gui_backend.probe_video")
    @patch("hockey_trimmer.gui_backend.subprocess.run")
    def test_single_file_without_video_is_rejected(self, run, probe):
        run.return_value.stdout = json.dumps({"streams": [{"codec_type": "audio"}]})
        with self.assertRaisesRegex(ValueError, "No video stream"):
            gui_backend.prepare_video(["audio.mp4"], self.temp.name)
        probe.assert_not_called()

    @patch("hockey_trimmer.gui_backend.probe_video")
    @patch("hockey_trimmer.gui_backend.stream_signature")
    def test_single_video_is_prepared(self, signature, probe):
        probe.return_value = self.info
        self.assertEqual(
            gui_backend.prepare_video(["video.mp4"], self.temp.name),
            ("video.mp4", self.info),
        )
        signature.assert_called_once_with("video.mp4")

    @patch("hockey_trimmer.gui_backend.concat_videos")
    @patch("hockey_trimmer.gui_backend.stream_signature")
    def test_incompatible_parts_stop_before_concatenation(self, signature, concat):
        signature.side_effect = [(("h264",),), (("hevc",),)]
        with self.assertRaisesRegex(ValueError, "incompatible"):
            gui_backend.prepare_video(["first.mp4", "second.mp4"], self.temp.name)
        concat.assert_not_called()

    @patch("hockey_trimmer.gui_backend.subprocess.run")
    def test_signature_ignores_volatile_container_fields(self, run):
        first = {
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "profile": "High",
                    "level": 31,
                    "width": 1280,
                    "height": 720,
                    "r_frame_rate": "30/1",
                    "time_base": "1/90000",
                    "extradata_hash": "aaa",
                }
            ]
        }
        second = {
            "streams": [
                {
                    "index": 1,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "profile": "High",
                    "level": 40,
                    "width": 1280,
                    "height": 720,
                    "r_frame_rate": "30000/1001",
                    "time_base": "1/1000",
                    "extradata_hash": "bbb",
                }
            ]
        }
        run.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=json.dumps(first)),
            subprocess.CompletedProcess([], 0, stdout=json.dumps(second)),
        ]
        self.assertEqual(
            gui_backend.stream_signature("part1.mp4"),
            gui_backend.stream_signature("part2.mp4"),
        )

    @patch("hockey_trimmer.gui_backend.subprocess.run")
    def test_signature_wraps_ffprobe_and_json_errors(self, run):
        run.side_effect = subprocess.CalledProcessError(1, ["ffprobe"])
        with self.assertRaisesRegex(ValueError, "Could not read media streams"):
            gui_backend.stream_signature("broken.mp4")
        run.side_effect = None
        run.return_value.stdout = "{not json"
        with self.assertRaisesRegex(ValueError, "Could not read media streams"):
            gui_backend.stream_signature("broken.mp4")
        run.return_value.stdout = json.dumps({"format": {}})
        with self.assertRaisesRegex(ValueError, "Could not read media streams"):
            gui_backend.stream_signature("broken.mp4")

    @patch("hockey_trimmer.gui_backend.probe_video")
    @patch("hockey_trimmer.gui_backend.concat_videos")
    @patch("hockey_trimmer.gui_backend.stream_signature")
    def test_compatible_parts_are_joined_in_order(self, signature, concat, probe):
        signature.return_value = (("h264",),)
        concat.return_value = True
        probe.return_value = self.info
        paths = ["first.mp4", "second.mp4"]
        path, info = gui_backend.prepare_video(paths, self.temp.name)
        concat.assert_called_once_with(paths, path, cancel_event=None)
        self.assertTrue(Path(path).name.startswith(".hockey-trimmer-concat-"))
        self.assertEqual(info, self.info)

    @patch("hockey_trimmer.gui_backend.concat_videos")
    @patch("hockey_trimmer.gui_backend.stream_signature")
    def test_cancelled_prepare_cleans_temp_file(self, signature, concat):
        signature.return_value = (("h264",),)
        event = threading.Event()
        concat.side_effect = gui_backend.Cancelled()
        with self.assertRaises(gui_backend.Cancelled):
            gui_backend.prepare_video(
                ["first.mp4", "second.mp4"], self.temp.name, cancel_event=event
            )
        self.assertEqual(os.listdir(self.directory), [])

    def test_choose_concat_dir_prefers_writable_input_dir(self):
        input_dir = self.directory / "inputs"
        fallback_dir = self.directory / "fallback"
        input_dir.mkdir()
        fallback_dir.mkdir()
        sample = input_dir / "part1.mp4"
        sample.touch()
        self.assertEqual(
            gui_backend.choose_concat_dir([str(sample)], str(fallback_dir)),
            str(input_dir.resolve()),
        )
        with patch(
            "hockey_trimmer.gui_backend.tempfile.mkstemp",
            side_effect=PermissionError("read-only"),
        ):
            self.assertEqual(
                gui_backend.choose_concat_dir([str(sample)], str(fallback_dir)),
                str(fallback_dir),
            )

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    def test_export_never_overwrites_or_leaves_partial_file(self, trimmer):
        target = self.directory / "result.mp4"
        trimmer.return_value.info = self.info

        def write_output(path, *args, **kwargs):
            Path(path).write_bytes(b"finished")
            return True

        trimmer.return_value.trim.side_effect = write_output
        gui_backend.export_video("source", str(target), 1, 10, False)
        self.assertEqual(target.read_bytes(), b"finished")
        with self.assertRaises(FileExistsError):
            gui_backend.export_video("source", str(target), 1, 10, False)
        self.assertEqual(list(self.directory.iterdir()), [target])

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    def test_export_race_preserves_existing_destination(self, trimmer):
        target = self.directory / "result.mp4"
        trimmer.return_value.info = self.info

        def race(path, *args, **kwargs):
            Path(path).write_bytes(b"new")
            target.write_bytes(b"other")
            return True

        trimmer.return_value.trim.side_effect = race
        with self.assertRaises(FileExistsError):
            gui_backend.export_video("source", str(target), 1, 10, True)
        self.assertEqual(target.read_bytes(), b"other")
        self.assertEqual(list(self.directory.iterdir()), [target])

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    @patch("hockey_trimmer.gui_backend.os.link")
    def test_export_falls_back_without_hard_links(self, link, trimmer):
        target = self.directory / "out.mp4"
        link.side_effect = OSError(errno.EOPNOTSUPP, "Operation not supported")
        trimmer.return_value.info = self.info

        def write_output(path, *args, **kwargs):
            Path(path).write_bytes(b"fallback-data")
            return True

        trimmer.return_value.trim.side_effect = write_output
        gui_backend.export_video("source", str(target), 0, 10, True)
        self.assertEqual(target.read_bytes(), b"fallback-data")
        self.assertEqual(list(self.directory.iterdir()), [target])

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    @patch("hockey_trimmer.gui_backend.os.link")
    def test_export_fallback_race_preserves_existing_file(self, link, trimmer):
        target = self.directory / "out.mp4"
        link.side_effect = OSError(errno.EOPNOTSUPP, "Operation not supported")
        trimmer.return_value.info = self.info

        def race(path, *args, **kwargs):
            Path(path).write_bytes(b"new")
            target.write_bytes(b"existing")
            return True

        trimmer.return_value.trim.side_effect = race
        with self.assertRaises(FileExistsError):
            gui_backend.export_video("source", str(target), 0, 10, True)
        self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(list(self.directory.iterdir()), [target])

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    def test_export_validates_directory_and_hevc_forwarding(self, trimmer):
        missing_dir = self.directory / "missing" / "out.mp4"
        with self.assertRaisesRegex(ValueError, "does not exist"):
            gui_backend.export_video("source", str(missing_dir), 0, 10)
        trimmer.assert_not_called()

        target = self.directory / "out.mp4"
        trimmer.return_value.info = self.info
        with patch(
            "hockey_trimmer.gui_backend.tempfile.mkstemp",
            side_effect=PermissionError(errno.EACCES, "Permission denied"),
        ):
            with self.assertRaisesRegex(RuntimeError, "Cannot write to output folder"):
                gui_backend.export_video("source", str(target), 0, 10)

        def write_output(path, *args, **kwargs):
            self.assertTrue(kwargs["hevc"])
            self.assertFalse(kwargs["snap_keyframes"])
            Path(path).write_bytes(b"hevc")
            return True

        trimmer.return_value.trim.side_effect = write_output
        gui_backend.export_video("source", str(target), 1, 10, False, hevc=True)
        self.assertEqual(target.read_bytes(), b"hevc")

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    def test_cancelled_export_cleans_up_temporary_file(self, trimmer):
        trimmer.return_value.info = self.info
        trimmer.return_value.trim.side_effect = gui_backend.Cancelled()
        event = threading.Event()
        with self.assertRaises(gui_backend.Cancelled):
            gui_backend.export_video(
                "source",
                str(self.directory / "out.mp4"),
                0,
                10,
                False,
                cancel_event=event,
            )
        self.assertEqual(os.listdir(self.directory), [])

    @patch("hockey_trimmer.gui_backend.VideoTrimmer")
    def test_failed_export_cleans_up_temporary_file(self, trimmer):
        trimmer.return_value.info = self.info
        trimmer.return_value.trim.return_value = False
        with self.assertRaisesRegex(RuntimeError, "could not export"):
            gui_backend.export_video(
                "source", str(self.directory / "out.mp4"), 0, 10, False
            )
        self.assertEqual(os.listdir(self.directory), [])


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "FFmpeg tools are required",
)
class TestDesktopMediaIntegration(unittest.TestCase):
    def test_rejects_audio_only_and_differently_rotated_video(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = str(Path(directory) / "audio.m4a")
            video = str(Path(directory) / "video.mp4")
            rotated = str(Path(directory) / "rotated.mp4")
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=duration=1",
                    audio,
                ],
                check=True,
            )
            with self.assertRaisesRegex(ValueError, "No video stream"):
                gui_backend.prepare_video([audio], directory)
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=160x120:rate=10:duration=1",
                    "-c:v",
                    "libx264",
                    video,
                ],
                check=True,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    video,
                    "-c",
                    "copy",
                    "-metadata:s:v:0",
                    "rotate=90",
                    rotated,
                ],
                check=True,
            )
            if gui_backend.stream_signature(video) == gui_backend.stream_signature(
                rotated
            ):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-y",
                        "-display_rotation",
                        "90",
                        "-i",
                        video,
                        "-c",
                        "copy",
                        rotated,
                    ],
                    check=True,
                )
            with self.assertRaisesRegex(ValueError, "incompatible"):
                gui_backend.prepare_video([video, rotated], directory)

    def test_prepare_and_export_compatible_parts_and_reject_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [str(Path(directory) / f"part{i}.mkv") for i in range(3)]
            for path, size in zip(paths, ("160x120", "160x120", "320x240")):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"testsrc2=size={size}:rate=10:duration=2",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        path,
                    ],
                    check=True,
                )
            with self.assertRaisesRegex(ValueError, "incompatible"):
                gui_backend.prepare_video([paths[0], paths[2]], directory)
            source, info = gui_backend.prepare_video(paths[:2], directory)
            self.assertGreater(info.duration, 3.5)
            for reencode in (False, True):
                output = str(Path(directory) / f"result-{reencode}.mkv")
                gui_backend.export_video(source, output, 0.5, 2.5, reencode)
                self.assertGreater(gui_backend.probe_video(output).duration, 0)
