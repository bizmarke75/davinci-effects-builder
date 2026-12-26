# DaVinci Effects Builder (`dveb`)

Unified Stage 2 & Stage 3 companion to **Hook Management System (HMS)** (`C:\github\projects\hook-management-system-main`) for **DaVinci Resolve Free (21.x+)**, **Google Drive (`G:\`)**, and **Google Colab GPU**.

---

## About

**DaVinci Effects Builder (`dveb`)** eliminates manual Fusion Lua coding, scattered scratch folders, and multi-step export glue in 337 West Productions' music-video hook pipeline. Because **DaVinci Resolve Free** disables external Python/IPC scripting, `dveb` uses 100% Free-tier native interchange formats — compiled Fusion macro bundles (`.drfx`), enriched OpenTimelineIO timelines (`.otio`), and lossless WAV/FFmpeg finishing — driven from a single `hook.json` manifest shared across your local PC, `G:\My Drive\DaVinci_Hook_Pipeline`, and Google Colab GPU.

---

## Scope

### In Scope (Owned by `dveb`)
- **Stage-1 HMS Ingestion (`hms_bridge.py`):** Reads HMS `rollback/run_NNN/manifest.json`, ordered shots (`shot1..shotN`), trimmed master WAVs, and `*_thebeats.txt` transient timestamps, mapping every beat to exact per-shot local frame numbers (`24 fps`). Also supports standalone non-HMS folders.
- **Modular Resolve Free Fusion FX Compiler (`fx_compiler.py`, `fx_presets.py`, `drfx_packager.py`):** Compiles 13 verified Free-tier native Fusion effects and frame-0-safe `Open Sans` Title Cards across 4 brand lanes (`PAINLESS`, `PUBLIC_EXECUTION`, `DOC_BTM`, `CLEAN_DAYLIGHT`) into both per-hook frame-locked `.drfx` bundles and a reusable **337 West Master FX Library `.drfx`**.
- **OTIO Timeline Enrichment & Beat-Cut Slicing (`otio_enricher.py`):** Produces Resolve-ready `.otio` timelines with color-coded FX/hit markers, optional rapid beat-cut shot slicing (with V2 Adjustment Clip cues), dialogue-aware audio tracks, optional multi-section pre-cut WAVs, and Markdown operator run sheets.
- **Local Web Studio UI & CLI (`cli.py`, `web_studio.py`, `web/index.html`):** Zero-dependency Python CLI and 337 West dark-industrial local Web UI for clicking beat pins, toggling FX parameters, building bundles, and triggering mastering.
- **BIZMARKE — THE BLACK SIGNAL Brand Integration (`brand_assets.py`):** Manages `G:\My Drive\DaVinci_Hook_Pipeline\Brand_Assets\` for your standalone Direction B emblem & watermark PNGs, enforces the **70/20/10 palette & 10% Crimson Accent Rule**, auto-places a `V2 - Brand Emblem Sting` track in `.otio`, burns optional Direction B corner watermarks, and renders **`bizmarke_branded` 9:16 Shorts** (top Direction B emblem + `BIZMARKE // THE BLACK SIGNAL`, centered uncropped 16:9 hook, bottom Track Title + crimson rules).
- **Hybrid Post-Resolve Mastering (`master_finisher.py`, `colab/hook_master_worker.ipynb`):**
  - **Local PC (FFmpeg):** Instant `DNxHR HQ` → Lanczos + unsharp `1080p_Master.mp4` (`CRF 14`, `320k AAC`), `9:16` vertical Shorts (`blur_pillar` or `center_crop`), `1:1` Square promo, EBU R128 loudness audit, and optional copy to `Videos\`.
  - **Colab GPU (`G:\` synced):** Optional pre-Resolve `demucs` drum/vocal stem hit detection and Real-ESRGAN `720p → 1080p` shot upscaling, plus post-Resolve AI `1080p/4K` upscaling, multi-aspect delivery, LUFS audit, and `faster-whisper` timed `.srt` captions.

### Out of Scope (Owned by Companion Tools)
- **Stage-1 Audio Hook Detection & Shot Renaming:** Owned by **Hook Management System (HMS)** (`hook-management-system-main`). `dveb` reads HMS manifests read-only and never mutates HMS rollback history or raw shot names.
- **Interactive NLE Timeline Playback & Fusion Rendering:** Owned locally by **DaVinci Resolve Free** on Windows (Resolve Free has no headless/Colab Linux renderer or external IPC API).
- **Studio-Only ResolveFX / Third-Party OFX:** Strictly excluded so every generated `.drfx` renders watermark-free on Resolve Free.

---

## End-to-End Pipeline

| Stage | Tool | Output |
| :--- | :--- | :--- |
| **Stage 1** | **Hook Management System (HMS)** | BPM/RMS hook window, `*_thebeats.txt`, `shot1..shotN`, 24-bit trimmed WAV, base `.otio` + rollback manifest. |
| **Stage 2** | **DaVinci Effects Builder (`dveb`)** | `hook.json`, beat-locked `.drfx` FX + Title pack, enriched/beat-cut `.otio`, `Shot_and_Effects_List.md`. |
| **Stage 2.5** | **DaVinci Resolve Free (Local Windows)** | Import `.drfx` + `.otio`, drop shot macros, export `DNxHR HQ .mov` (for local finish) or `NVIDIA H.265 50 Mbps` (for Colab GPU) into `03_resolve_export/`. |
| **Stage 3** | **Local FFmpeg or Colab GPU (`G:\`)** | `1080p_Master.mp4` / `4K_AI_Master.mp4`, `9x16_Shorts.mp4`, `1x1_Square.mp4`, `captions.srt`, LUFS report in `04_masters/`. |

---

## Shared Drive Folder Layout

Default root (configurable via `dveb config --pipeline-root`): `G:\My Drive\DaVinci_Hook_Pipeline`

```text
G:\My Drive\DaVinci_Hook_Pipeline\
├── Brand_Assets\
│   ├── bizmarke_direction_b_emblem.png   # Drop standalone 4/4-wing Direction B PNG here
│   └── bizmarke_direction_b_watermark.png # Optional bone-white corner watermark silhouette
├── Master_FX_Library\
│   └── 337West_Master_FX_Library.drfx    # Install once in Resolve Free for quick reuse
└── Hooks\
    └── <slug>\
        ├── hook.json                     # Single source of truth (local UI + CLI + Colab)
        ├── 01_source\                    # Optional mirrored clips/WAV for Colab pre-Resolve jobs
        ├── 02_resolve_bundle\            # <slug>_FX_Pack.drfx, <slug>_FX_Timeline.otio, Run Sheet
        ├── 03_resolve_export\            # Drop Resolve Free export (.mov / .mp4) here
        └── 04_masters\                   # 1080p / 4K Master, 9:16 Shorts, 1:1 Square, captions.srt
```

---

## Quick Start (Zero Pip Dependencies Required)

Requires Windows 10/11, Python 3.10+, and `ffmpeg`/`ffprobe` on `PATH`.

```powershell
# Optional editable install so `dveb` works from anywhere:
pip install -e . --no-build-isolation

# 1. List your existing HMS runs
python -m dveb hms-list

# 2. Launch the 337 West Local Web Studio UI (or double-click launch_studio.bat)
python -m dveb ui

# --- OR drive everything from the CLI ---

# 3. Import your latest HMS run with a brand lane preset
python -m dveb import-hms latest --preset PAINLESS

# 4. Build the Resolve Free bundle (.drfx + enriched .otio + Run Sheet)
python -m dveb build <slug>

# 5. Build the one-time reusable 337 West Master FX Library .drfx
python -m dveb build-master-pack

# 6. Check Brand_Assets/ and run the 10% Crimson Brand Bible audit
python -m dveb brand-check <slug> --init-assets

# 7. After exporting from Resolve Free into 03_resolve_export/, run Local Fast Finish
python -m dveb finish <slug> --shorts --shorts-mode bizmarke_branded --watermark --copy-videos
```

---

## Resolve Free Guardrails Enforced Automatically

- Strictly Free-tier native Fusion operators (`BrightnessContrast`, `SoftGlow`, `DirectionalBlur`, `Blur`, `Sharpen`, `Transform`, `ChannelBoolean` singular, `FilmGrain`, `EllipseMask`, `RectangleMask`, `Background`, `TextPlus`, `Merge`).
- `SoftGlow` `Gain` automatically clamped `<= 0.38` to eliminate highlight blowouts.
- Every `Transform` forces `Edges = Input { Value = 3, }` (Mirror) so shakes/zooms never expose black bars.
- Titles use `UseFrameFormatSettings = 1`, bundled `Open Sans` (`Regular`/`Bold`), and safe frame-0 visibility.
- `.drfx` archives always use POSIX forward slashes (`/`) and atomic zero-byte-protected writes.

---

## Verification & Self-Tests

```powershell
python -m dveb selftest
python -m unittest discover -s tests -v
```
