# AGENTS.md — DaVinci Effects Builder (`dveb`)

You are working on **DaVinci Effects Builder (`dveb`)**, the Stage 2 & Stage 3 companion to **Hook Management System (HMS)** (`C:\github\projects\hook-management-system-main`). It compiles native **DaVinci Resolve Free (21.x+)** Fusion `.setting` macros and `.drfx` bundles, enriches HMS OpenTimelineIO (`.otio`) timelines with FX markers and rapid beat-cuts, and coordinates hybrid Local FFmpeg + Google Drive (`G:\`) + Google Colab GPU post-Resolve mastering.

## Engineering Standards (Aligned with HMS)

1. **Windows-First & Zero Heavy Runtime Dependencies:** Core CLI, compiler, packager, OTIO enricher, local finisher, and Web Studio UI rely strictly on Python 3.10+ standard library plus `ffmpeg`/`ffprobe` on `PATH`.
2. **Atomic File Writes (Zero-Byte Protection):** Never overwrite `.json`, `.setting`, `.otio`, `.drfx`, `.wav`, `.md`, or `.mp4` directly. Always write to a sibling temp file, flush + `os.fsync()` (for file handles), verify non-zero bytes, and commit via `os.replace()`.
3. **Resolve Free Native Fusion Guardrails:**
   - Strictly Free-tier Fusion nodes only: `BrightnessContrast`, `SoftGlow`, `DirectionalBlur`, `Blur`, `Sharpen`, `Transform`, `ChannelBoolean` (singular — never `ChannelBooleans`), `FilmGrain`, `EllipseMask`, `RectangleMask`, `Background`, `TextPlus`, `Merge`.
   - Always `Tools = ordered() { ... }` (never `SubTree`).
   - Always `Edges = Input { Value = 3, }` on `Transform` shakes/zooms.
   - Standard `SoftGlow` `Gain` clamped to `<= 0.38` and `Threshold >= 0.70` (titles `>= 0.40`).
   - Titles always use `UseFrameFormatSettings = 1`, `Open Sans` (`Regular`/`Bold`), and never fade frame 0 to `Gain = 0`.
   - `.drfx` ZIP archives always use POSIX forward slashes (`/`).
4. **Mandatory `--selftest` Drivers:** Every Python module under `dveb/` must implement `run_selftest() -> bool` and support `python -m dveb.<module> --selftest` using isolated `tempfile.TemporaryDirectory()`.
5. **Verification Gate:** Run `python -m dveb selftest` and `python -m unittest discover -s tests -v`, plus a zero-byte tracked-file check before reporting completion.
