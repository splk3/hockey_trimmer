# AGENTS.md

This repository keeps all agent-facing project instructions in this file.

- This file is the single source of truth for coding and collaboration guidance.
- The file at .github/copilot-instructions.md exists only as a pointer to this file.
- Do not add new project-specific agent instructions to .github/copilot-instructions.md.
- If instructions change, update AGENTS.md first and keep the Copilot instructions file minimal.

## Project overview

This repository is a Python CLI for analyzing ice hockey game footage, detecting scoreboard overlays, tracking the lifecycle of a complete game, and trimming raw recordings to the first complete game. The top-level entrypoint is `hockey_trimmer.py`; the main library code lives under `hockey_trimmer/`.

The workflow is intentionally split by responsibility:

- CLI and end-to-end orchestration live in `hockey_trimmer/cli.py`
- Desktop GUI (PySide6 / QtMultimedia) lives in `hockey_trimmer/gui.py`
- GUI media preparation, compatibility checks, and safe export live in `hockey_trimmer/gui_backend.py`
- Scoreboard detection and ROI-based OCR live in `hockey_trimmer/detector.py`
- Game progression and completion logic live in `hockey_trimmer/timeline.py`
- FFmpeg/ffprobe integration and trimming logic live in `hockey_trimmer/trimmer.py`
- Packaging and AppImage assets live in `pyproject.toml`, `packaging/`, and `scripts/gui_entry.py`

## Build, test, and lint commands

Prerequisites from the project docs:

- Python 3.11+
- FFmpeg and FFprobe installed on the host
- Optional: Tesseract OCR for custom OCR fallback scenarios

Install dependencies in a repo-local virtual environment that is not tracked by git:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt
# Optional: include the Linux desktop GUI dependencies (PySide6)
pip install -e '.[gui,dev]'
```

- Keep the virtual environment under the repo root as `.venv`.
- Do not commit `.venv` or other local environment artifacts to git.
- If needed, ensure `.venv/` is ignored by your local git config or `.git/info/exclude`.

Run the full test suite (use `QT_QPA_PLATFORM=offscreen` in headless environments to run GUI tests):

```bash
python -m unittest discover -s tests -v
QT_QPA_PLATFORM=offscreen python -m unittest tests.test_gui tests.test_gui_backend -v
```

Run a single test module or class:

```bash
python -m unittest tests.test_cli -v
python -m unittest tests.test_detector -v
python -m unittest tests.test_timeline.TestGameTimelineTracker -v
```

Run a specific test method:

```bash
python -m unittest tests.test_cli.TestCLI.test_parse_args_valid -v
```

Local linting equivalents for the repo's dev dependencies:

```bash
python -m flake8 hockey_trimmer tests
python -m black --check hockey_trimmer tests
```

CI behavior in this repo:

- `.github/workflows/test.yml` runs `python -m unittest discover -s tests -v` on Python 3.11, 3.12, and 3.13, plus `gui-test` on `ubuntu-24.04` with PySide6 and `QT_QPA_PLATFORM=offscreen`.
- `.github/workflows/release.yml` builds and smoke-tests the Linux x86-64 AppImage on `ubuntu-24.04` (including bundling `libxcb-cursor.so.0`, verifying Qt plugin linkage with `ldd`, and running `--smoke-test <video>`), and publishes version-verified `v*` tag releases with `--clobber`.
- `.github/workflows/linter.yml` validates the codebase with Super-Linter, including Python Black and Flake8.

## High-level architecture

The codebase is built around a video-analysis pipeline that samples frames over time, recognizes scoreboard state, and decides when the first complete game starts and ends.

1. `cli.py`
   - Parses CLI flags such as `-i/--input`, `-o/--output`, `--check`, `--preset`, `--roi`, and `--reencode`.
   - `-i` is repeatable: multiple inputs are first concatenated in order (`trimmer.concat_videos`, stream copy, video/audio only) into a sibling Matroska temp `<stem>.concat.<RAND6>.tmp.mkv` of the output (system temp dir for `--check` without `-o`), which is always removed in a `finally`. Single-input runs never create it.
   - Calls `analyze_video()` to scan the file and infer cut boundaries.
   - Uses `VideoTrimmer` only after a valid game is found.

2. `detector.py`
   - Maintains preset ROI layouts for `blackbear`, `top_left`, and `top_center` scoreboard positions.
   - Crops the frame into subregions for period, clock, and score detection.
   - Uses `ScoreboardOCR` to parse game state from each sampled frame.

3. `timeline.py`
   - Implements the game lifecycle as a finite state machine: searching for start, period transitions, intermissions, overtime, completion.
   - Ignores incomplete earlier games and locks onto the first valid Period 1 -> Period 3 / OT sequence.
   - Produces `GameBoundaries` and timeline event logs used by the CLI report.

4. `trimmer.py`
   - Uses FFprobe for video metadata and FFmpeg for frame extraction.
   - Optionally snaps trims to nearby keyframes for fast stream-copy cuts.
   - Supports lossless `-c copy`, H.264 re-encoding with `--reencode`, or HEVC with `--hevc`.
   - Provides `external_process_env()` and `sanitized_external_env()` so frozen AppImage builds keep PyInstaller's bundled libraries out of host `ffmpeg`, `ffprobe`, and `tesseract` processes, plus optional `cancel_event` polling for GUI cancellation.

5. `gui.py` and `gui_backend.py`
   - `gui.py` provides the guided PySide6 workflow (`MainWindow`, `RoiImage` with live drag preview & keyboard control, playback step/mute controls, pre/post buffer spinboxes, timeline event viewer, Fast copy / H.264 / HEVC export modes, and `--smoke-test [video]`).
   - `gui_backend.py` handles stream compatibility checks, disk-backed concat temp placement (`choose_concat_dir`), cancellable media preparation, and non-overwriting hybrid export (atomic `os.link()` with `O_CREAT | O_EXCL` fallback for exFAT/FAT/SMB).

The test suite mirrors this split with `test_cli.py`, `test_detector.py`, `test_gui.py`, `test_gui_backend.py`, `test_ocr.py`, `test_timeline.py`, and `test_trimmer.py`.

## Key conventions

- Keep the pipeline responsibilities separated: CLI orchestrates, detector inspects frames, timeline decides lifecycle state, trimmer handles ffmpeg operations.
- Prefer the `--check` mode when validating detection logic; it is the lowest-risk way to inspect boundaries without writing output files.
- ROI values are normalized to 0.0-1.0 coordinates when passed as `--roi`; detector presets and custom ROIs are interpreted relative to the frame size.
- The project favors lossless stream-copy trimming by default; keyframe snapping is part of the normal workflow unless `--no-keyframe-snap`, `--reencode`, or `--hevc` is chosen.
- `--hevc` and `--reencode` are mutually exclusive. HEVC uses libx265 / fast / CRF 21, copied audio, hvc1 tagging, and passthrough frame timing; it writes directly to the requested output, without a second trim copy.
- A single 0:00 clock reading never ends the game: `GameTimelineTracker` enters `PENDING_GAME_END` and confirms the clock does not resume for `end_confirm_window` seconds (sampled every `end_confirm_interval`). Clock values that drop faster than real elapsed time are rejected as OCR misreads.
- `analyze_video()` must call `timeline.finalize()` after the scan loop so a candidate final horn is resolved when the footage runs out mid-confirmation.
- Period and clock OCR for the `blackbear` preset uses `OverlayTemplateMatcher` (ocr.py) with real-overlay templates in `hockey_trimmer/assets/blackbear/`. Rebuild them with `python scripts/build_ocr_templates.py --videos-dir temp_videos` (hand-labelled samples live in that script).
 Other presets use generic OCR; Blackbear also falls back to generic OCR when specialized matching cannot read a glyph confidently. Matchers must return `None` when uncertain rather than guessing a period.
- Blackbear period matching isolates glyph ink from the blue tab/background. Confidently recognized unsupported digits (such as operator-error digit5) abstain without generic fallback; they are never mapped to P3/OT. An unknown period may retain established terminal-period context for clock-end confirmation, but cannot establish that context itself.
- The reviewed regression corpus under `tests/fixtures/regression/` has a combined 15 MiB PNG/JSON budget. Frozen traces test timeline/orchestration, not OCR; refresh observations from original footage after OCR changes while preserving independent review.
- `GameTimelineTracker` only trusts a period after `PERIOD_CONFIRM_COUNT` consecutive agreeing readings. While searching for the start, a confirmed P2/P3/OT resets the Period 1 candidate, a Period 1 clock must reach `min_period_start_clock` (default 480s) to seed a candidate, and an overlay gap of `start_gap_reset` seconds (default 300s) resets it.
- Time values are treated as seconds throughout the codebase, and CLI output uses `HH:MM:SS` formatting only for reporting.
- Tests use standard-library `unittest` rather than a pytest-specific convention, even though pytest is available in dev dependencies.

## Repository-specific expectations

- New functionality should generally be added in the module that owns the concern rather than in a catch-all utility.
- When editing detection behavior, validate both the timeline state transitions and the CLI output path; this project is tuned around end-to-end game detection rather than isolated helper logic.
- If a change affects trimming semantics, check whether it is correct for both the default stream-copy path and the `--reencode` path.
