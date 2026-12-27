# AGENTS.md — DaVinci Effects Builder (`dveb`)

You are working on **DaVinci Effects Builder (`dveb`)**, the Stage 2 & Stage 3 companion to **Hook Management System (HMS)** (`C:\github\projects\hook-management-system-main`). It compiles native **DaVinci Resolve Free (21.x+)** Fusion `.setting` macros and `.drfx` bundles, enriches HMS OpenTimelineIO (`.otio`) timelines with FX markers and rapid beat-cuts, and coordinates hybrid Local FFmpeg + Google Drive (`G:\`) + Google Colab GPU post-Resolve mastering.

## Engineering Standards (Aligned with Global AGENTS.md & HMS)

1. **Windows-First & Zero Heavy Runtime Dependencies:** Core CLI, compiler, packager, OTIO enricher, local finisher, and Web Studio UI rely strictly on Python 3.10+ standard library plus `ffmpeg`/`ffprobe` on `PATH`. Always use `pathlib.Path` (never fragile string concatenation or Linux-only path assumptions).
2. **Modular Python Standards & Frequent Debug-Friendly Commenting:**
   - **Single-Responsibility Functions:** Break logic into small, pure, testable functions. Never dump multi-step processing, file I/O, network calls, and UI state into one monolithic function.
   - **Module Docstrings:** Begin every Python script with a clear module docstring describing its **purpose**, **inputs/outputs**, **dependencies**, and **CLI / `--selftest` usage**.
   - **Section Banners:** Organize every module with clean section banners (e.g., `# === 1. CONFIGURATION & CONSTANTS ===`, `# === 2. VALIDATION & HELPERS ===`, `# === 3. CORE PROCESSING ===`, `# === 4. SELFTEST & CLI ===`).
   - **Comment Often for Fast Debugging & Troubleshooting:** Write plain-English inline comments directly above non-obvious steps, branch conditions, math/DSP/Lua formulas, regexes, API/subprocess/ZIP/HTTP calls, fallback paths, and state mutations explaining both **what** the block does and **why** (including Resolve Free and Windows edge cases/gotchas).
   - **Explicit Type Hints & Docstrings:** Every public function must declare input/output type hints and a concise docstring covering parameters, return values, and failure modes.
   - **Traceable Step-by-Step Logging:** Use Python's `logging` module (`logger.debug`/`info`/`warning`/`exception`) with structured context (paths, slugs, counts, key parameters, full tracebacks) at major phase starts, fallback branches, and completion boundaries. Never swallow errors with bare `except:` blocks, and never print diagnostics to `stdout` from library modules (so JSON CLI commands stay clean).
   - **Early Validation & No Silent Data Loss:** Validate file existence, non-zero byte size, required config keys, and expected formats up front with actionable error messages before reading, transforming, or overwriting data.
3. **Atomic File Writes (Zero-Byte Protection):** Never overwrite `.json`, `.setting`, `.otio`, `.drfx`, `.wav`, `.md`, or `.mp4` directly. Always write to a sibling temp file in the same directory, `flush()` + `os.fsync()` (for file handles), verify non-zero bytes, and commit via `os.replace()`. Clean up temp files in `except` blocks on failure.
4. **Resolve Free Native Fusion Guardrails:**
   - Strictly Free-tier Fusion nodes only: `BrightnessContrast`, `SoftGlow`, `DirectionalBlur`, `Blur`, `Sharpen`, `Transform`, `ChannelBoolean` (singular — never `ChannelBooleans`), `FilmGrain`, `EllipseMask`, `RectangleMask`, `Background`, `TextPlus`, `Merge`.
   - Always `Tools = ordered() { ... }` (never `SubTree`).
   - Always `Edges = Input { Value = 3, }` on `Transform` shakes/zooms.
   - Standard `SoftGlow` `Gain` clamped to `<= 0.38` and `Threshold >= 0.70` (titles `>= 0.40`).
   - Titles always use `UseFrameFormatSettings = 1`, `Open Sans` (`Regular`/`Bold`), and never fade frame 0 to `Gain = 0`.
   - `.drfx` ZIP archives always use POSIX forward slashes (`/`).
5. **Mandatory `--selftest` Drivers:** Every Python module under `dveb/` must implement `run_selftest() -> bool` and support `python -m dveb.<module> --selftest` using isolated `tempfile.TemporaryDirectory()`.
6. **Safe Git & Workflow Hygiene:**
   - Never run `git push --force`, `git reset --hard`, or `git clean -fd` without explicit user approval.
   - Verify no tracked `.py`, `.html`, `.json`, or `.md` file has been truncated to 0 bytes before staging or committing.
   - Present a concise plan and file-impact list before large refactors touching more than 2 files, and never commit scratch scripts, API keys, build outputs, caches, or raw media renders.
7. **Verification Gate:** Run `python -m dveb selftest` and `python -m unittest discover -s tests -v`, plus a zero-byte tracked-file check before reporting completion.
