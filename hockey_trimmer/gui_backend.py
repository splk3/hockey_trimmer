"""Media preparation and safe export helpers for the desktop application."""

import errno
import json
import os
from pathlib import Path
import subprocess
import tempfile

from .trimmer import (
    OperationCancelled,
    VideoTrimmer,
    concat_videos,
    external_process_env,
    probe_video,
)


class Cancelled(OperationCancelled):
    """The user cancelled an in-progress desktop operation."""


_COMPAT_FIELDS = (
    "codec_type",
    "codec_name",
    "profile",
    "codec_tag_string",
    "width",
    "height",
    "pix_fmt",
    "sample_aspect_ratio",
    "sample_fmt",
    "sample_rate",
    "channels",
    "channel_layout",
)

_HARDLINK_UNSUPPORTED_ERRNOS = (
    errno.EOPNOTSUPP,
    errno.EXDEV,
    errno.EPERM,
    errno.ENOSYS,
    errno.EINVAL,
)


def check_dependencies():
    import shutil

    return [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]


def stream_signature(path):
    """Read stream parameters required for safe stream-copy concatenation."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            env=external_process_env(),
        )
        data = json.loads(result.stdout)
    except (subprocess.CalledProcessError, json.JSONDecodeError, OSError) as exc:
        raise ValueError(
            f"Could not read media streams from {Path(path).name}."
        ) from exc
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list):
        raise ValueError(f"Could not read media streams from {Path(path).name}.")
    video = [s for s in streams if s.get("codec_type") == "video"][:1]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not video:
        raise ValueError(f"No video stream found in {path}")
    return tuple(
        tuple(s.get(field) for field in _COMPAT_FIELDS)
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


def choose_concat_dir(paths, fallback_dir):
    """Prefer the first input's directory over /tmp tmpfs when writable."""
    if not paths:
        return str(fallback_dir)
    parent = Path(paths[0]).resolve().parent
    try:
        fd, probe_path = tempfile.mkstemp(prefix=".hockey-trimmer-probe-", dir=parent)
        os.close(fd)
        os.unlink(probe_path)
        return str(parent)
    except OSError:
        return str(fallback_dir)


def prepare_video(paths, directory, *, cancel_event=None):
    if not paths:
        raise ValueError("Choose at least one video file.")
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled()
    reference = stream_signature(paths[0])
    if len(paths) == 1:
        path = paths[0]
        created_temp = False
    else:
        for part in paths[1:]:
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled()
            if stream_signature(part) != reference:
                raise ValueError(
                    "These parts have incompatible video or audio stream "
                    f"characteristics: {Path(paths[0]).name} and {Path(part).name}. "
                    "They cannot be joined safely without re-encoding."
                )
        fd, path = tempfile.mkstemp(
            prefix=".hockey-trimmer-concat-", suffix=".tmp.mkv", dir=directory
        )
        os.close(fd)
        created_temp = True
        try:
            if not concat_videos(paths, path, cancel_event=cancel_event):
                raise RuntimeError(
                    "FFmpeg could not join these parts without re-encoding. "
                    "Check that the files are complete and compatible."
                )
        except Exception:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            raise
    try:
        info = probe_video(path)
        if info.duration <= 0:
            raise ValueError("The video has no usable duration.")
    except Exception:
        if created_temp:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        raise
    return path, info


def export_video(
    source,
    destination,
    start,
    end,
    reencode=False,
    *,
    hevc=False,
    cancel_event=None,
):
    """Write to a private sibling, then atomically create the requested name."""
    if reencode and hevc:
        raise ValueError("H.264 and HEVC modes are mutually exclusive.")
    target = Path(destination).absolute()
    if not target.parent.is_dir():
        raise ValueError(f"Output folder does not exist: {target.parent}")
    if os.path.lexists(target):
        raise FileExistsError(f"Output already exists: {target}")
    if not 0 <= start < end:
        raise ValueError("The clip end must be later than its start.")
    trimmer = VideoTrimmer(source)
    if end > trimmer.info.duration:
        raise ValueError("The clip end is beyond the video duration.")
    try:
        fd, temporary = tempfile.mkstemp(
            prefix=".hockey-trimmer-", suffix=target.suffix, dir=target.parent
        )
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write to output folder {target.parent}: {exc.strerror or exc}"
        ) from exc
    os.close(fd)
    try:
        if not trimmer.trim(
            temporary,
            start,
            end,
            reencode=reencode,
            snap_keyframes=not (reencode or hevc),
            hevc=hevc,
            cancel_event=cancel_event,
        ):
            raise RuntimeError(
                "FFmpeg could not export the clip. Check the output format "
                "and available disk space."
            )
        # Prefer an atomic hard link; fall back to O_EXCL reservation on
        # filesystems without hard links (e.g. exFAT, FAT32, many SMB mounts).
        try:
            os.link(temporary, target)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in _HARDLINK_UNSUPPORTED_ERRNOS:
                raise
            reserved_fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            os.close(reserved_fd)
            try:
                os.replace(temporary, target)
            except Exception:
                try:
                    os.unlink(target)
                except OSError:
                    pass
                raise
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
