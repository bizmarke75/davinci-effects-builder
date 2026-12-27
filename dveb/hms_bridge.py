"""Stage-1 Hook Management System (HMS) bridge and Hook Pipeline registry.

Purpose:
    Discover completed HMS runs (`rollback/manifest_index.json`), parse beat lists
    (`*_thebeats.txt`) and hook windows (`*_hooktimestamp.txt`), map global beat
    timestamps into per-shot local frame anchors, import HMS runs or standalone
    folders into canonical `hook.json` specs, and list live pipeline statuses.

Inputs / Outputs:
    - Reads HMS run manifests, beats/timestamp text files, and video shot directories.
    - Writes canonical `<pipeline_root>/Hooks/<slug>/hook.json` specs via `atomic_io`.

Dependencies:
    Python 3.10+ standard library plus `dveb.atomic_io`, `dveb.brand_assets`,
    `dveb.config`, `dveb.fx_presets`, and `dveb.media_tools`.

CLI Usage:
    python -m dveb.hms_bridge --selftest
"""

from __future__ import annotations

import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dveb.atomic_io import read_json, write_json_atomic
from dveb.brand_assets import default_brand_config, ensure_brand_assets_dir
from dveb.config import ensure_hook_dirs, sanitize_slug, win_to_colab_path
from dveb.fx_presets import get_preset_stack, normalize_preset_name
from dveb.media_tools import safe_probe

logger = logging.getLogger(__name__)


# === 1. CONSTANTS & HMS TEXT PARSERS ===

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
EXPORT_EXTENSIONS = {".mov", ".mp4", ".mkv"}


def parse_beats_file(beats_path: str | Path) -> list[float]:
    """Parse an HMS `<slug>_thebeats.txt` file into sorted beat timestamps in seconds."""
    target = Path(beats_path)
    if not target.is_file():
        return []
    beats: list[float] = []
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        text = raw_line.strip()
        if not text:
            continue
        try:
            val = float(text)
            if val >= 0.0:
                beats.append(round(val, 4))
        except ValueError:
            logger.warning("Skipping non-numeric beat line %r in %s", text, target)
    # Deduplicate and sort so downstream frame mapping is strictly monotonic.
    return sorted(set(beats))


def parse_hook_timestamp_file(ts_path: str | Path) -> dict[str, float]:
    """Parse an HMS `<slug>_hooktimestamp.txt` 3-line file (start, end, duration)."""
    target = Path(ts_path)
    if not target.is_file():
        return {"start_sec": 0.0, "end_sec": 40.0, "duration_sec": 40.0}
    vals: list[float] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            vals.append(float(text))
        except ValueError:
            continue
    if len(vals) >= 3:
        return {"start_sec": vals[0], "end_sec": vals[1], "duration_sec": vals[2]}
    if len(vals) == 2:
        return {"start_sec": vals[0], "end_sec": vals[1], "duration_sec": max(0.0, vals[1] - vals[0])}
    return {"start_sec": 0.0, "end_sec": 40.0, "duration_sec": 40.0}


# === 2. HMS MANIFEST DISCOVERY ===


def list_hms_runs(hms_root: str | Path) -> list[dict[str, Any]]:
    """List all HMS runs from `rollback/manifest_index.json`, newest first."""
    root = Path(hms_root).expanduser()
    rollback_dir = root / "rollback"
    index_path = rollback_dir / "manifest_index.json"
    if not index_path.is_file():
        logger.debug("HMS manifest index not found at %s", index_path)
        return []

    index = read_json(index_path)
    run_ids = index.get("runs", [])
    summaries: list[dict[str, Any]] = []

    # Iterate manifest_index.json in reverse so newest HMS runs appear at the top of CLI/UI lists.
    for run_id in reversed(run_ids):
        manifest_path = rollback_dir / str(run_id) / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            m = read_json(manifest_path)
        except Exception as exc:
            logger.warning("Skipping unreadable HMS manifest %s: %s", manifest_path, exc)
            continue

        output_dir = Path(m.get("output_dir") or (root / "output"))
        wav_name = m.get("wav") or ""
        beats_name = m.get("beats") or ""
        otio_name = m.get("otio") or ""
        summaries.append(
            {
                "run_id": m.get("run_id", run_id),
                "slug": m.get("slug", ""),
                "status": m.get("status", "unknown"),
                "timestamp": m.get("timestamp", ""),
                "completed_at": m.get("completed_at", ""),
                "renders_dir": m.get("renders_dir", ""),
                "output_dir": str(output_dir),
                "audio_input": m.get("audio_input", ""),
                "shot_count": len(m.get("rename_map") or []),
                "marker_count": int(m.get("marker_count", 0)),
                "wav": wav_name,
                "beats": beats_name,
                "otio": otio_name,
                "has_wav": bool(wav_name and (output_dir / wav_name).is_file()),
                "has_beats": bool(beats_name and (output_dir / beats_name).is_file()),
                "has_otio": bool(otio_name and (output_dir / otio_name).is_file()),
                "manifest_path": str(manifest_path),
            }
        )
    return summaries


def load_hms_run(hms_root: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Load a full HMS run manifest by run_id (or newest completed run when None/'latest')."""
    root = Path(hms_root).expanduser()
    runs = list_hms_runs(root)
    if not runs:
        raise FileNotFoundError(f"No HMS runs found under {root / 'rollback'}")

    chosen_id: str | None = None
    if not run_id or run_id.lower() == "latest":
        completed = [r for r in runs if r.get("status") == "completed"]
        chosen_id = (completed[0] if completed else runs[0])["run_id"]
    else:
        for item in runs:
            if item["run_id"] == run_id or item["slug"] == run_id:
                chosen_id = item["run_id"]
                break
        if chosen_id is None:
            raise FileNotFoundError(f"HMS run '{run_id}' not found under {root / 'rollback'}")

    manifest_path = root / "rollback" / chosen_id / "manifest.json"
    return read_json(manifest_path)


# === 3. BEAT-TO-SHOT MAPPING & HIT SELECTION ===


def map_beats_to_shots(
    beats: list[float],
    shots: list[dict[str, Any]],
    fps: float = 24.0,
) -> list[dict[str, Any]]:
    """Attach timeline offsets and per-shot local beat frames to every shot dict."""
    # Walk shots sequentially using cumulative frame cursors to avoid floating-point drift.
    cursor_frame = 0
    for shot in shots:
        frames = max(1, int(round(float(shot.get("frames", 240)))))
        start_frame = cursor_frame
        end_frame = cursor_frame + frames
        start_sec = start_frame / fps
        end_sec = end_frame / fps

        local_beats: list[dict[str, Any]] = []
        for beat_idx, beat_sec in enumerate(beats):
            if start_sec <= beat_sec < end_sec:
                local_sec = round(beat_sec - start_sec, 4)
                local_frame = int(round(local_sec * fps))
                # Clamp inside [0, frames - 1] so rounding never places a hit past clip EOF.
                local_frame = max(0, min(frames - 1, local_frame))
                local_beats.append(
                    {
                        "beat_index": beat_idx,
                        "timeline_sec": round(beat_sec, 4),
                        "timeline_frame": int(round(beat_sec * fps)),
                        "local_sec": local_sec,
                        "local_frame": local_frame,
                    }
                )

        shot["start_frame"] = start_frame
        shot["end_frame"] = end_frame
        shot["start_sec"] = round(start_sec, 4)
        shot["end_sec"] = round(end_sec, 4)
        shot["duration_sec"] = round(frames / fps, 4)
        shot["local_beats"] = local_beats
        cursor_frame = end_frame
    return shots


def auto_select_hit_frames(
    local_beats: list[dict[str, Any]],
    total_frames: int,
    max_hits: int = 2,
) -> list[int]:
    """Pick evenly spaced interior beat frames inside a shot as default FX hit anchors."""
    if not local_beats or max_hits <= 0:
        return []
    # Leave an 8-frame margin at head and tail so impact shakes/flashes don't collide with cuts.
    interior = [
        b["local_frame"]
        for b in local_beats
        if 8 <= b["local_frame"] <= max(8, total_frames - 8)
    ]
    if not interior:
        return []
    if len(interior) <= max_hits:
        return sorted(set(interior))
    picks: list[int] = []
    step = len(interior) / float(max_hits + 1)
    for k in range(1, max_hits + 1):
        idx = min(len(interior) - 1, int(round(k * step)))
        picks.append(interior[idx])
    return sorted(set(picks))


def _resolve_hms_artifact(
    manifest: dict[str, Any],
    hms_root: Path,
    field: str,
) -> Path | None:
    """Resolve an HMS artifact filename across output_dir, rollback backups, and default output/."""
    name = manifest.get(field)
    if not name:
        return None
    # Search order: manifest output_dir -> renders_dir -> run rollback backup -> repo output/.
    candidates: list[Path] = []
    if manifest.get("output_dir"):
        candidates.append(Path(manifest["output_dir"]) / name)
    if manifest.get("renders_dir"):
        candidates.append(Path(manifest["renders_dir"]) / name)
    run_id = manifest.get("run_id")
    if run_id:
        candidates.append(hms_root / "rollback" / str(run_id) / "backups" / name)
    candidates.append(hms_root / "output" / name)

    for cand in candidates:
        if cand.is_file():
            return cand
    logger.debug("HMS artifact '%s' (%s) not found in candidates; returning primary path", field, name)
    return candidates[0] if candidates else None


# === 4. HOOK IMPORT & PIPELINE REGISTRY ===


def _title_from_slug(slug: str) -> str:
    clean = slug.replace("_hms_final", "").replace("_master", "").replace("_suno", "")
    return " ".join(part for part in clean.replace("-", "_").split("_") if part).upper() or slug.upper()


def import_hms_run_to_hook(
    hms_root: str | Path,
    run_id: str | None,
    pipeline_root: str | Path,
    preset: str = "PAINLESS",
    slug_override: str | None = None,
    probe_media_files: bool = True,
    create_dirs: bool = True,
) -> dict[str, Any]:
    """Import an HMS run manifest into a canonical `<pipeline_root>/Hooks/<slug>/hook.json`."""
    hms_path = Path(hms_root).expanduser()
    manifest = load_hms_run(hms_path, run_id)
    preset_key = normalize_preset_name(preset)

    raw_slug = slug_override or manifest.get("slug") or manifest.get("run_id", "hook")
    slug = sanitize_slug(raw_slug)
    dirs = ensure_hook_dirs(pipeline_root, slug, create=create_dirs)
    if create_dirs:
        ensure_brand_assets_dir(pipeline_root, create=True)

    renders_dir = Path(manifest.get("renders_dir") or ".")
    wav_path = _resolve_hms_artifact(manifest, hms_path, "wav")
    beats_path = _resolve_hms_artifact(manifest, hms_path, "beats")
    ts_path = _resolve_hms_artifact(manifest, hms_path, "hooktimestamp")
    otio_path = _resolve_hms_artifact(manifest, hms_path, "otio")

    beats = parse_beats_file(beats_path) if beats_path and beats_path.is_file() else []
    hook_window = (
        parse_hook_timestamp_file(ts_path)
        if ts_path and ts_path.is_file()
        else {"start_sec": 0.0, "end_sec": 40.0, "duration_sec": 40.0}
    )

    rename_map = manifest.get("rename_map") or []
    shot_filenames = [entry.get("new") or entry.get("original") for entry in rename_map if entry]
    if not shot_filenames and renders_dir.is_dir():
        shot_filenames = sorted(
            p.name for p in renders_dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        )

    default_fps = 24.0
    fallback_shot_sec = (
        hook_window["duration_sec"] / max(1, len(shot_filenames))
        if hook_window["duration_sec"] > 0
        else 8.0
    )

    shots: list[dict[str, Any]] = []
    detected_res = "1280x720"
    detected_fps = default_fps

    for idx, fname in enumerate(shot_filenames, start=1):
        shot_path = renders_dir / str(fname)
        meta = safe_probe(shot_path) if probe_media_files else {"exists": shot_path.is_file()}
        online = bool(meta.get("exists"))
        if online and meta.get("width", 0) > 0 and meta.get("height", 0) > 0:
            detected_res = f"{meta['width']}x{meta['height']}"
            detected_fps = float(meta.get("fps") or default_fps)
            frames = int(meta.get("frames") or round(float(meta.get("duration", fallback_shot_sec)) * detected_fps))
            width = int(meta["width"])
            height = int(meta["height"])
        else:
            frames = max(24, int(round(fallback_shot_sec * detected_fps)))
            width, height = (int(x) for x in detected_res.split("x"))

        shots.append(
            {
                "index": idx,
                "name": f"Shot {idx} - {Path(str(fname)).stem}",
                "macro_label": f"Shot{idx}_{preset_key}",
                "path": str(shot_path),
                "media_online": online,
                "frames": frames,
                "source_frames": frames,
                "source_start_frame": 0,
                "fps": detected_fps,
                "width": width,
                "height": height,
                "keep_audio": False,
                "preset": preset_key,
                "fx_stack": get_preset_stack(preset_key),
                "hit_frames": [],
                "beat_cut": {"enabled": False, "every_n_beats": 1, "min_cut_frames": 6},
                "transition_in": {"type": "none", "frames": 0},
                "markers": [],
            }
        )

    map_beats_to_shots(beats, shots, fps=detected_fps)
    for shot in shots:
        shot["hit_frames"] = auto_select_hit_frames(
            shot.get("local_beats", []),
            int(shot["frames"]),
            max_hits=2,
        )

    wav_meta = safe_probe(wav_path) if (wav_path and probe_media_files) else {"exists": False}
    sample_rate = int(wav_meta.get("sample_rate") or 48000)
    wav_dur = float(wav_meta.get("duration") or hook_window["duration_sec"] or 40.0)

    pack_name = sanitize_slug(slug)
    title_text = _title_from_slug(slug)
    total_video_frames = sum(int(s["frames"]) for s in shots)
    now_iso = datetime.now(timezone.utc).isoformat()

    hook_spec: dict[str, Any] = {
        "schema_version": 1,
        "slug": slug,
        "project_name": title_text.title(),
        "timeline_name": f"{pack_name}_FX_Timeline",
        "pack_name": pack_name,
        "brand_lane": preset_key,
        "status": "imported",
        "created_at": now_iso,
        "updated_at": now_iso,
        "hms_source": {
            "run_id": manifest.get("run_id"),
            "hms_root": str(hms_path),
            "audio_input": manifest.get("audio_input", ""),
            "renders_dir": str(renders_dir),
            "output_dir": str(manifest.get("output_dir") or ""),
            "trimmed_wav": str(wav_path) if wav_path else "",
            "trimmed_wav_duration_sec": round(wav_dur, 6),
            "beats_file": str(beats_path) if beats_path else "",
            "hooktimestamp_file": str(ts_path) if ts_path else "",
            "hms_otio": str(otio_path) if otio_path else "",
            "hook_window": hook_window,
        },
        "timeline": {
            "fps": detected_fps,
            "resolution": detected_res,
            "sample_rate": sample_rate,
            "lead_silence_sec": 0.0,
            "include_beat_ruler_markers": True,
            "precut_slices": [],
        },
        "beats": beats,
        "shots": shots,
        "title_card": {
            "enabled": True,
            "style": "black_signal" if preset_key in ("PAINLESS", "PUBLIC_EXECUTION") else "documentary",
            "title": title_text,
            "subtitle": "BIZMARKE — THE BLACK SIGNAL",
            "duration_sec": 4.0,
            "accent_hex": "#BC151D",
            "start_frame": total_video_frames,
        },
        "brand": default_brand_config(),
        "paths": {
            "hook_dir": str(dirs["hook_dir"]),
            "colab_hook_dir": win_to_colab_path(dirs["hook_dir"]),
            "source_dir": str(dirs["source_dir"]),
            "bundle_dir": str(dirs["bundle_dir"]),
            "export_dir": str(dirs["export_dir"]),
            "masters_dir": str(dirs["masters_dir"]),
            "hook_json": str(dirs["hook_json"]),
            "drfx_path": str(dirs["bundle_dir"] / f"{pack_name}_FX_Pack.drfx"),
            "otio_path": str(dirs["bundle_dir"] / f"{pack_name}_FX_Timeline.otio"),
            "run_sheet_path": str(dirs["bundle_dir"] / f"{pack_name}_Shot_and_Effects_List.md"),
            "precut_wav_path": str(dirs["bundle_dir"] / f"{pack_name}_PreCut.wav"),
        },
        "mastering": {
            "local_crf": 14,
            "local_preset": "slow",
            "target_resolution": "1920x1080",
            "unsharp": "5:5:0.45:3:3:0.0",
            "audio_bitrate": "320k",
            "shorts_mode": "blur_pillar",
            "copy_to_videos_dir": True,
            "colab_upscale_mode": "realesrgan_2x",
            "colab_make_shorts": True,
            "colab_make_square": True,
            "colab_whisper_srt": True,
            "target_lufs": -14.0,
        },
        "artifacts": {},
    }

    if create_dirs:
        write_json_atomic(dirs["hook_json"], hook_spec)
    logger.info("Imported HMS run '%s' -> hook '%s' (%d shots, %d beats)", manifest.get("run_id"), slug, len(shots), len(beats))
    return hook_spec


def import_folder_to_hook(
    renders_dir: str | Path,
    wav_path: str | Path,
    slug: str,
    pipeline_root: str | Path,
    preset: str = "PAINLESS",
    beats_file: str | Path | None = None,
    probe_media_files: bool = True,
    create_dirs: bool = True,
) -> dict[str, Any]:
    """Create a canonical `hook.json` from any standalone folder of video shots + WAV audio."""
    rdir = Path(renders_dir).expanduser()
    if not rdir.is_dir():
        raise FileNotFoundError(f"Renders directory not found: {rdir}")
    shot_files = sorted(
        p for p in rdir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    )
    if not shot_files:
        raise ValueError(f"No video files found in {rdir}")

    safe_slug = sanitize_slug(slug)
    preset_key = normalize_preset_name(preset)
    dirs = ensure_hook_dirs(pipeline_root, safe_slug, create=create_dirs)
    if create_dirs:
        ensure_brand_assets_dir(pipeline_root, create=True)

    beats = parse_beats_file(beats_file) if beats_file else []
    detected_res = "1280x720"
    detected_fps = 24.0
    shots: list[dict[str, Any]] = []

    for idx, sp in enumerate(shot_files, start=1):
        meta = safe_probe(sp) if probe_media_files else {"exists": True}
        if meta.get("exists") and meta.get("width", 0) > 0:
            detected_res = f"{meta['width']}x{meta['height']}"
            detected_fps = float(meta.get("fps") or 24.0)
            frames = int(meta.get("frames") or round(float(meta.get("duration", 10.0)) * detected_fps))
            width = int(meta["width"])
            height = int(meta["height"])
        else:
            frames = 240
            width, height = (int(x) for x in detected_res.split("x"))

        shots.append(
            {
                "index": idx,
                "name": f"Shot {idx} - {sp.stem}",
                "macro_label": f"Shot{idx}_{preset_key}",
                "path": str(sp),
                "media_online": bool(meta.get("exists")),
                "frames": frames,
                "source_frames": frames,
                "source_start_frame": 0,
                "fps": detected_fps,
                "width": width,
                "height": height,
                "keep_audio": False,
                "preset": preset_key,
                "fx_stack": get_preset_stack(preset_key),
                "hit_frames": [],
                "beat_cut": {"enabled": False, "every_n_beats": 1, "min_cut_frames": 6},
                "transition_in": {"type": "none", "frames": 0},
                "markers": [],
            }
        )

    map_beats_to_shots(beats, shots, fps=detected_fps)
    for shot in shots:
        shot["hit_frames"] = auto_select_hit_frames(shot.get("local_beats", []), int(shot["frames"]), max_hits=2)

    wpath = Path(wav_path).expanduser()
    wmeta = safe_probe(wpath) if probe_media_files else {"exists": wpath.is_file()}
    total_video_frames = sum(int(s["frames"]) for s in shots)
    wav_dur = float(wmeta.get("duration") or (total_video_frames / detected_fps))
    sample_rate = int(wmeta.get("sample_rate") or 48000)

    pack_name = safe_slug
    title_text = _title_from_slug(safe_slug)
    now_iso = datetime.now(timezone.utc).isoformat()

    hook_spec: dict[str, Any] = {
        "schema_version": 1,
        "slug": safe_slug,
        "project_name": title_text.title(),
        "timeline_name": f"{pack_name}_FX_Timeline",
        "pack_name": pack_name,
        "brand_lane": preset_key,
        "status": "imported",
        "created_at": now_iso,
        "updated_at": now_iso,
        "hms_source": {
            "run_id": None,
            "hms_root": "",
            "audio_input": str(wpath),
            "renders_dir": str(rdir),
            "output_dir": str(rdir),
            "trimmed_wav": str(wpath),
            "trimmed_wav_duration_sec": round(wav_dur, 6),
            "beats_file": str(beats_file) if beats_file else "",
            "hooktimestamp_file": "",
            "hms_otio": "",
            "hook_window": {"start_sec": 0.0, "end_sec": round(wav_dur, 4), "duration_sec": round(wav_dur, 4)},
        },
        "timeline": {
            "fps": detected_fps,
            "resolution": detected_res,
            "sample_rate": sample_rate,
            "lead_silence_sec": 0.0,
            "include_beat_ruler_markers": bool(beats),
            "precut_slices": [],
        },
        "beats": beats,
        "shots": shots,
        "title_card": {
            "enabled": True,
            "style": "black_signal" if preset_key in ("PAINLESS", "PUBLIC_EXECUTION") else "documentary",
            "title": title_text,
            "subtitle": "BIZMARKE — THE BLACK SIGNAL",
            "duration_sec": 4.0,
            "accent_hex": "#BC151D",
            "start_frame": total_video_frames,
        },
        "brand": default_brand_config(),
        "paths": {
            "hook_dir": str(dirs["hook_dir"]),
            "colab_hook_dir": win_to_colab_path(dirs["hook_dir"]),
            "source_dir": str(dirs["source_dir"]),
            "bundle_dir": str(dirs["bundle_dir"]),
            "export_dir": str(dirs["export_dir"]),
            "masters_dir": str(dirs["masters_dir"]),
            "hook_json": str(dirs["hook_json"]),
            "drfx_path": str(dirs["bundle_dir"] / f"{pack_name}_FX_Pack.drfx"),
            "otio_path": str(dirs["bundle_dir"] / f"{pack_name}_FX_Timeline.otio"),
            "run_sheet_path": str(dirs["bundle_dir"] / f"{pack_name}_Shot_and_Effects_List.md"),
            "precut_wav_path": str(dirs["bundle_dir"] / f"{pack_name}_PreCut.wav"),
        },
        "mastering": {
            "local_crf": 14,
            "local_preset": "slow",
            "target_resolution": "1920x1080",
            "unsharp": "5:5:0.45:3:3:0.0",
            "audio_bitrate": "320k",
            "shorts_mode": "blur_pillar",
            "copy_to_videos_dir": True,
            "colab_upscale_mode": "realesrgan_2x",
            "colab_make_shorts": True,
            "colab_make_square": True,
            "colab_whisper_srt": True,
            "target_lufs": -14.0,
        },
        "artifacts": {},
    }

    if create_dirs:
        write_json_atomic(dirs["hook_json"], hook_spec)
    logger.info("Imported folder '%s' -> hook '%s' (%d shots, %d beats)", rdir, safe_slug, len(shots), len(beats))
    return hook_spec


def list_pipeline_hooks(pipeline_root: str | Path) -> list[dict[str, Any]]:
    """Scan `<pipeline_root>/Hooks/*/hook.json` and return live dashboard summaries."""
    hooks_dir = Path(pipeline_root).expanduser() / "Hooks"
    if not hooks_dir.is_dir():
        return []

    results: list[dict[str, Any]] = []
    for hook_json in sorted(hooks_dir.glob("*/hook.json")):
        try:
            spec = read_json(hook_json)
        except Exception as exc:
            logger.warning("Skipping invalid hook.json at %s: %s", hook_json, exc)
            continue

        export_dir = Path(spec.get("paths", {}).get("export_dir") or (hook_json.parent / "03_resolve_export"))
        masters_dir = Path(spec.get("paths", {}).get("masters_dir") or (hook_json.parent / "04_masters"))
        bundle_dir = Path(spec.get("paths", {}).get("bundle_dir") or (hook_json.parent / "02_resolve_bundle"))

        exports = (
            sorted(
                [p.name for p in export_dir.iterdir() if p.is_file() and p.suffix.lower() in EXPORT_EXTENSIONS],
                reverse=True,
            )
            if export_dir.is_dir()
            else []
        )
        masters = (
            sorted(p.name for p in masters_dir.iterdir() if p.is_file())
            if masters_dir.is_dir()
            else []
        )
        drfx_exists = Path(spec.get("paths", {}).get("drfx_path") or "").is_file()
        otio_exists = Path(spec.get("paths", {}).get("otio_path") or "").is_file()

        # Live filesystem status priority: mastered > export_ready > bundle_built > imported.
        status = spec.get("status", "imported")
        if masters:
            status = "mastered"
        elif exports and status in ("imported", "bundle_built"):
            status = "export_ready"
        elif drfx_exists and otio_exists and status == "imported":
            status = "bundle_built"

        results.append(
            {
                "slug": spec.get("slug", hook_json.parent.name),
                "project_name": spec.get("project_name", hook_json.parent.name),
                "brand_lane": spec.get("brand_lane", "PAINLESS"),
                "status": status,
                "updated_at": spec.get("updated_at", ""),
                "hms_run_id": spec.get("hms_source", {}).get("run_id"),
                "shot_count": len(spec.get("shots") or []),
                "beat_count": len(spec.get("beats") or []),
                "drfx_exists": drfx_exists,
                "otio_exists": otio_exists,
                "exports": exports,
                "masters": masters,
                "bundle_dir": str(bundle_dir),
                "hook_json": str(hook_json),
            }
        )
    results.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
    return results


def resolve_hook_json_path(target: str | Path, pipeline_root: str | Path) -> Path:
    """Resolve either a direct path to `hook.json`, a hook directory, or a hook slug."""
    candidate = Path(target)
    if candidate.is_file():
        return candidate
    if candidate.is_dir() and (candidate / "hook.json").is_file():
        return candidate / "hook.json"
    by_slug = Path(pipeline_root).expanduser() / "Hooks" / sanitize_slug(str(target)) / "hook.json"
    if by_slug.is_file():
        return by_slug
    raise FileNotFoundError(f"Could not find hook.json for '{target}' (checked {candidate} and {by_slug})")


# === 5. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for HMS run discovery, beat mapping, and import."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hms = root / "hms"
            run_dir = hms / "rollback" / "run_001"
            renders = root / "renders"
            run_dir.mkdir(parents=True)
            renders.mkdir(parents=True)

            (renders / "shot1.mp4").write_bytes(b"fake1")
            (renders / "shot2.mp4").write_bytes(b"fake2")
            (renders / "demo_thebeats.txt").write_text("0.50\n2.50\n4.50\n6.50\n8.50\n", encoding="utf-8")
            (renders / "demo_hooktimestamp.txt").write_text("30.0\n40.0\n10.0\n", encoding="utf-8")

            write_json_atomic(hms / "rollback" / "manifest_index.json", {"schema_version": 1, "runs": ["run_001"]})
            write_json_atomic(
                run_dir / "manifest.json",
                {
                    "schema_version": 1,
                    "run_id": "run_001",
                    "status": "completed",
                    "slug": "demo_track",
                    "renders_dir": str(renders),
                    "output_dir": str(renders),
                    "wav": "demo_master_trimmed.wav",
                    "beats": "demo_thebeats.txt",
                    "hooktimestamp": "demo_hooktimestamp.txt",
                    "marker_count": 5,
                    "rename_map": [
                        {"original": "a.mp4", "new": "shot1.mp4"},
                        {"original": "b.mp4", "new": "shot2.mp4"},
                    ],
                },
            )

            runs = list_hms_runs(hms)
            assert len(runs) == 1 and runs[0]["slug"] == "demo_track"

            pipeline = root / "Pipeline"
            spec = import_hms_run_to_hook(
                hms_root=hms,
                run_id="latest",
                pipeline_root=pipeline,
                preset="PAINLESS",
                probe_media_files=False,
                create_dirs=True,
            )
            assert spec["slug"] == "demo_track"
            assert len(spec["shots"]) == 2
            assert len(spec["beats"]) == 5
            assert len(spec["shots"][0]["local_beats"]) == 3
            assert len(spec["shots"][1]["local_beats"]) == 2
            assert Path(spec["paths"]["hook_json"]).is_file()

            hooks = list_pipeline_hooks(pipeline)
            assert len(hooks) == 1 and hooks[0]["slug"] == "demo_track"

        print("[SELFTEST] dveb.hms_bridge: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.hms_bridge selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.hms_bridge: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb HMS bridge utilities")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
