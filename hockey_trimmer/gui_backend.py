"""Media preparation and safe export helpers for the desktop application."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from .trimmer import (
    VideoTrimmer,
    concat_videos,
    external_process_env,
    probe_video,
)


class Cancelled(Exception):
    """The user cancelled analysis."""


def check_dependencies():
    import shutil

    return [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]


def stream_signature(path):
    """Read stream parameters required for safe stream-copy concatenation."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_data_hash",
            "sha256",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
        env=external_process_env(),
    )
    fields = (
        "index",
        "codec_type",
        "codec_name",
        "profile",
        "level",
        "codec_tag_string",
        "width",
        "height",
        "pix_fmt",
        "sample_aspect_ratio",
        "r_frame_rate",
        "time_base",
        "sample_fmt",
        "sample_rate",
        "channels",
        "channel_layout",
        "extradata_hash",
    )
    streams = json.loads(result.stdout)["streams"]
    video = [s for s in streams if s.get("codec_type") == "video"][:1]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not video:
        raise ValueError(f"No video stream found in {path}")
    return tuple(
        tuple(s.get(field) for field in fields)
        + (
            s.get("tags", {}).get("rotate"),
            tuple(
                (side.get("displaymatrix"), side.get("rotation"))
                for side in s.get("side_data_list", [])
                if side.get("side_data_type") == "Display Matrix"
            ),
        )
        for s in video + audio
    )


def prepare_video(paths, directory):
    if not paths:
        raise ValueError("Choose at least one video file.")
    reference = stream_signature(paths[0])
    if len(paths) == 1:
        path = paths[0]
    else:
        for path in paths[1:]:
            if stream_signature(path) != reference:
                raise ValueError(
                    "These parts have incompatible video or audio stream "
                    f"characteristics: {Path(paths[0]).name} and {Path(path).name}. "
                    "They cannot be joined safely without re-encoding."
                )
        path = str(Path(directory) / "combined.mkv")
        if not concat_videos(paths, path):
            raise RuntimeError(
                "FFmpeg could not join these parts without re-encoding. "
                "Check that the files are complete and compatible."
            )
    info = probe_video(path)
    if info.duration <= 0:
        raise ValueError("The video has no usable duration.")
    return path, info


def export_video(source, destination, start, end, reencode):
    """Write to a private sibling, then atomically create the requested name."""
    target = Path(destination).absolute()
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Output already exists: {target}")
    if not 0 <= start < end:
        raise ValueError("The clip end must be later than its start.")
    with tempfile.TemporaryDirectory(
        prefix=".hockey-trimmer-check-", dir=target.parent
    ) as directory:
        probe = Path(directory) / "probe"
        probe.touch()
        try:
            os.link(probe, probe.with_name("link"))
        except OSError as exc:
            raise RuntimeError(
                "Cannot export to this location because hard links are unavailable. "
                "Choose a writable location on a filesystem that supports hard links."
            ) from exc
    fd, temporary = tempfile.mkstemp(
        prefix=".hockey-trimmer-", suffix=target.suffix, dir=target.parent
    )
    os.close(fd)
    try:
        trimmer = VideoTrimmer(source)
        if end > trimmer.info.duration:
            raise ValueError("The clip end is beyond the video duration.")
        if not trimmer.trim(
            temporary,
            start,
            end,
            reencode=reencode,
            snap_keyframes=not reencode,
        ):
            raise RuntimeError(
                "FFmpeg could not export the clip. Check the output format "
                "and available disk space."
            )
        # A hard link fails atomically if another process created the destination.
        os.link(temporary, target)
    finally:
        os.unlink(temporary)
