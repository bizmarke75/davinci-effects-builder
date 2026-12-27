"""Resolve Free OpenTimelineIO (`.otio`) enricher, beat-cut slicer, and bundle orchestrator.

Purpose:
    Build Resolve Free compatible `.otio` timelines (`RationalTime.1`, `Clip.2`,
    percent-encoded `file:///` media URLs), optionally slice shots on HMS beats,
    carve clip handles automatically for native `SMPTE_Dissolve` (`Transition.1`)
    transitions, place standalone Direction B emblem end stings on `V2`, generate
    operator markdown Run Sheets, and orchestrate the full per-hook build bundle.

Inputs / Outputs:
    - Reads/updates `<pipeline_root>/Hooks/<slug>/hook.json`.
    - Writes `.drfx`, `.otio`, optional pre-cut `.wav`/`.mp3`, and Run Sheet `.md` atomically.

Dependencies:
    Python 3.10+ standard library plus `dveb.atomic_io`, `dveb.brand_assets`,
    `dveb.config`, `dveb.drfx_packager`, `dveb.fx_presets`, `dveb.hms_bridge`, `dveb.media_tools`.

CLI Usage:
    python -m dveb.otio_enricher --selftest
"""

from __future__ import annotations

import logging
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dveb.atomic_io import read_json, write_json_atomic, write_text_atomic
from dveb.brand_assets import audit_brand_compliance, default_brand_config, resolve_emblem_path
from dveb.config import sanitize_slug, win_to_colab_path
from dveb.drfx_packager import build_hook_drfx
from dveb.fx_presets import get_preset_marker_color
from dveb.hms_bridge import map_beats_to_shots
from dveb.media_tools import build_precut_wav

logger = logging.getLogger(__name__)


# === 1. OTIO SCHEMA PRIMITIVES ===


def _rt(val: float, rate: float = 24.0) -> dict[str, Any]:
    # Resolve requires "RationalTime.1" (never legacy "Time.1").
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": float(rate), "value": float(val)}


def _tr(start: float, dur: float, rate: float = 24.0) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _rt(start, rate),
        "duration": _rt(dur, rate),
    }


def _marker(
    name: str,
    start_frame: float,
    color: str = "CYAN",
    comment: str = "",
    rate: float = 24.0,
) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Marker.2",
        "metadata": {},
        "name": name,
        "marked_range": _tr(start_frame, 1.0, rate),
        "color": color,
        "comment": comment,
    }


def file_url(path_str: str | Path) -> str:
    """Convert a Windows/POSIX path into a Resolve-safe percent-encoded `file:///` URL."""
    posix = str(path_str).replace("\\", "/")
    if posix.startswith("file:///"):
        return posix
    # Percent-encode spaces and reserved chars (e.g. "down the drain" -> "down%20the%20drain")
    # so Resolve Free locates source clips cleanly on Windows.
    encoded = urllib.parse.quote(posix.lstrip("/"), safe=":/()_-.,")
    return "file:///" + encoded


def _ext_ref(win_path: str, avail_dur: float, rate: float = 24.0) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "ExternalReference.1",
        "metadata": {},
        "name": Path(win_path).name,
        "available_range": _tr(0.0, avail_dur, rate),
        "available_image_bounds": None,
        "target_url": file_url(win_path),
    }


def _clip(
    name: str,
    win_path: str,
    start: float,
    dur: float,
    avail_dur: float,
    rate: float = 24.0,
    markers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Clip.2",
        "metadata": {},
        "name": name,
        "source_range": _tr(start, dur, rate),
        "effects": [],
        "markers": markers or [],
        "enabled": True,
        "media_references": {"DEFAULT_MEDIA": _ext_ref(win_path, avail_dur, rate)},
        "active_media_reference_key": "DEFAULT_MEDIA",
    }


def _gap(dur: float, rate: float = 24.0) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Gap.1",
        "metadata": {},
        "name": "",
        "source_range": _tr(0.0, dur, rate),
        "effects": [],
        "markers": [],
        "enabled": True,
    }


def _transition(
    name: str,
    in_offset: float,
    out_offset: float,
    transition_type: str = "SMPTE_Dissolve",
    rate: float = 24.0,
) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Transition.1",
        "metadata": {},
        "name": name,
        "transition_type": transition_type,
        "in_offset": _rt(in_offset, rate),
        "out_offset": _rt(out_offset, rate),
    }


def _track(name: str, kind: str, children: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Track.1",
        "metadata": {},
        "name": name,
        "source_range": None,
        "effects": [],
        "markers": [],
        "enabled": True,
        "children": children,
        "kind": kind,
    }


# === 2. BEAT-CUT SLICING & TIMELINE BUILDER ===


def _compute_beat_cut_points(
    local_beats: list[dict[str, Any]],
    total_frames: int,
    every_n_beats: int = 1,
    min_cut_frames: int = 6,
) -> list[int]:
    """Return sorted interior cut frames inside a shot based on HMS beat timestamps."""
    step = max(1, int(every_n_beats))
    min_gap = max(2, int(min_cut_frames))
    selected = [int(b["local_frame"]) for i, b in enumerate(local_beats) if i % step == 0]
    # Keep cuts >= min_gap away from both previous cut and clip EOF to avoid 1-2 frame flashes.
    cuts: list[int] = [0]
    for frame in sorted(set(selected)):
        if frame - cuts[-1] >= min_gap and total_frames - frame >= min_gap:
            cuts.append(frame)
    cuts.append(total_frames)
    return cuts


def build_enriched_otio(hook_spec: dict[str, Any]) -> dict[str, Any]:
    """Generate and atomically write the Resolve Free enriched `.otio` timeline."""
    tl_cfg = hook_spec.get("timeline") or {}
    fps = float(tl_cfg.get("fps", 24.0))
    sr = float(tl_cfg.get("sample_rate", 48000.0))
    lead_silence_sec = float(tl_cfg.get("lead_silence_sec", 0.0))
    include_beat_ruler = bool(tl_cfg.get("include_beat_ruler_markers", True))

    pack_name = sanitize_slug(hook_spec.get("pack_name") or hook_spec.get("slug") or "Hook_Pack")
    shots = hook_spec.get("shots") or []
    beats = hook_spec.get("beats") or []
    logger.info("Building enriched OTIO for '%s' (%d shot(s), %d beat(s), fps=%g)", pack_name, len(shots), len(beats), fps)
    map_beats_to_shots(beats, shots, fps=fps)

    v1_clips: list[dict[str, Any]] = []
    a1_dialogue: list[dict[str, Any]] = []
    tl_markers: list[dict[str, Any]] = []

    has_kept_dialogue = any(bool(s.get("keep_audio")) for s in shots)
    cursor_frame = 0
    beat_cut_summary: list[dict[str, Any]] = []
    transitions_added = 0

    for shot_pos, shot in enumerate(shots):
        idx = int(shot.get("index", shot_pos + 1))
        total_frames = max(1, int(round(float(shot.get("frames", 240)))))
        avail_frames = max(total_frames, int(round(float(shot.get("source_frames") or total_frames))))
        src_start = max(0, int(round(float(shot.get("source_start_frame", 0)))))
        shot_path = str(shot.get("path") or "")
        shot_name = str(shot.get("name") or f"Shot {idx}")
        effect_name = str(shot.get("compiled_effect_name") or f"{idx:02d}_Shot{idx}")
        color = get_preset_marker_color(str(shot.get("preset") or hook_spec.get("brand_lane") or "PAINLESS"))
        hits = sorted({int(f) for f in (shot.get("hit_frames") or []) if 0 <= int(f) < total_frames})

        # Optional native OTIO Transition.1 (SMPTE_Dissolve) entering this shot from previous V1 clip
        tr_cfg = shot.get("transition_in") or {}
        tr_type = str(tr_cfg.get("type") or "none")
        tr_frames = int(tr_cfg.get("frames") or 0)
        if shot_pos > 0 and tr_type == "SMPTE_Dissolve" and tr_frames >= 2 and v1_clips:
            in_off = max(1, tr_frames // 2)
            out_off = max(1, tr_frames - in_off)

            # Ensure outgoing (previous) V1 clip has >= out_off tail handle frames inside available_range;
            # otherwise Resolve clips or drops the dissolve on import.
            prev_clip = v1_clips[-1]
            if prev_clip.get("OTIO_SCHEMA") == "Clip.2":
                p_start = float(prev_clip["source_range"]["start_time"]["value"])
                p_dur = float(prev_clip["source_range"]["duration"]["value"])
                p_avail = float(prev_clip["media_references"]["DEFAULT_MEDIA"]["available_range"]["duration"]["value"])
                tail_handle = p_avail - (p_start + p_dur)
                if tail_handle < out_off and p_dur > (out_off - tail_handle + 4):
                    shrink = out_off - tail_handle
                    prev_clip["source_range"]["duration"]["value"] = float(p_dur - shrink)
                    cursor_frame = max(0, int(round(cursor_frame - shrink)))
                    logger.debug("Carved %.0ff tail handle on outgoing clip '%s'", shrink, prev_clip["name"])

            # Ensure incoming clip has >= in_off head handle frames without exceeding avail_frames.
            if src_start < in_off and total_frames > in_off + 4:
                head_need = in_off - src_start
                src_start = in_off
                if src_start + total_frames > avail_frames:
                    total_frames = max(4, avail_frames - src_start)
                logger.debug("Carved %.0ff head handle on incoming clip '%s'", head_need, shot_name)

            v1_clips.append(
                _transition(
                    name=f"Cross Dissolve ({in_off + out_off}f)",
                    in_offset=float(in_off),
                    out_offset=float(out_off),
                    transition_type="SMPTE_Dissolve",
                    rate=fps,
                )
            )
            transitions_added += 1

        if src_start + total_frames > avail_frames:
            avail_frames = src_start + total_frames

        bc = shot.get("beat_cut") or {}
        if bc.get("enabled") and shot.get("local_beats"):
            cuts = _compute_beat_cut_points(
                shot["local_beats"],
                total_frames,
                every_n_beats=int(bc.get("every_n_beats", 1)),
                min_cut_frames=int(bc.get("min_cut_frames", 6)),
            )
            num_slices = max(1, len(cuts) - 1)
            beat_cut_summary.append({"shot_index": idx, "slices": num_slices})
            for s_idx in range(num_slices):
                c0 = cuts[s_idx]
                c1 = cuts[s_idx + 1]
                c_markers = []
                if s_idx == 0:
                    c_markers.append(
                        _marker(
                            f"FX (V2 Adj): {effect_name}",
                            0,
                            "ORANGE",
                            f"Pre-sliced on {num_slices} beats — place Effects > {pack_name} > {effect_name} on V2 Adjustment Clip",
                            fps,
                        )
                    )
                v1_clips.append(
                    _clip(
                        f"{shot_name} [Beat {s_idx + 1}/{num_slices}]",
                        shot_path,
                        float(src_start + c0),
                        float(c1 - c0),
                        float(avail_frames),
                        fps,
                        c_markers,
                    )
                )
            tl_markers.append(
                _marker(
                    f"{idx:02d} {shot_name} ({num_slices} Beat Cuts)",
                    float(cursor_frame),
                    "ORANGE",
                    f"Pre-sliced on HMS beats — place Effects > {pack_name} > {effect_name} on V2 Adjustment Clip",
                    fps,
                )
            )
        else:
            clip_markers = [
                _marker(
                    f"FX: {effect_name}",
                    float(src_start),
                    color,
                    f"Apply: Effects > {pack_name} > {effect_name}",
                    fps,
                )
            ]
            for hf in hits:
                clip_markers.append(
                    _marker(
                        f"HIT f{hf}",
                        float(src_start + hf),
                        "YELLOW",
                        f"Baked FX hit anchor @ shot frame {hf} ({hf / fps:.2f}s)",
                        fps,
                    )
                )
            for custom_m in shot.get("markers") or []:
                clip_markers.append(
                    _marker(
                        str(custom_m.get("name", "Marker")),
                        float(src_start + float(custom_m.get("frame", 0))),
                        str(custom_m.get("color", "CYAN")),
                        str(custom_m.get("comment", "")),
                        fps,
                    )
                )
            v1_clips.append(
                _clip(
                    shot_name,
                    shot_path,
                    float(src_start),
                    float(total_frames),
                    float(avail_frames),
                    fps,
                    clip_markers,
                )
            )
            tl_markers.append(
                _marker(
                    f"{idx:02d} {shot_name}",
                    float(cursor_frame),
                    color,
                    f"Drop Effects > {pack_name} > {effect_name}",
                    fps,
                )
            )

        for hf in hits:
            tl_markers.append(
                _marker(
                    f"HIT: Shot{idx} f{hf}",
                    float(cursor_frame + hf),
                    "YELLOW",
                    f"Beat-locked FX hit ({(cursor_frame + hf) / fps:.2f}s)",
                    fps,
                )
            )

        if has_kept_dialogue:
            if shot.get("keep_audio"):
                a1_dialogue.append(
                    _clip(
                        f"{shot_name} Dialogue",
                        shot_path,
                        0.0,
                        float(total_frames),
                        float(total_frames),
                        fps,
                    )
                )
            else:
                a1_dialogue.append(_gap(float(total_frames), fps))

        cursor_frame += total_frames

    # Optional Blue beat ruler markers from HMS *_thebeats.txt
    if include_beat_ruler and beats:
        for b_idx, beat_sec in enumerate(beats, start=1):
            b_frame = round(float(beat_sec) * fps)
            if 0 <= b_frame <= cursor_frame + int(round(fps * 10)):
                tl_markers.append(
                    _marker(
                        f"Beat {b_idx}",
                        float(b_frame),
                        "BLUE",
                        f"HMS transient beat @ {beat_sec:.3f}s",
                        fps,
                    )
                )

    # End Title Card marker
    tc = hook_spec.get("title_card") or {}
    if tc.get("enabled"):
        tc_name = str(tc.get("compiled_title_name") or f"{pack_name}_TitleCard")
        tc_dur = float(tc.get("duration_sec", 4.0))
        tc_start = int(tc.get("start_frame") if tc.get("start_frame") is not None else cursor_frame)
        tl_markers.append(
            _marker(
                f"TITLE CARD ({tc_dur:.1f}s)",
                float(tc_start),
                "MAGENTA",
                f"Drag Titles > {pack_name} > {tc_name} onto V1/V2",
                fps,
            )
        )

    # Choose master audio track: PreCut WAV if built, otherwise HMS trimmed WAV
    paths = hook_spec.get("paths") or {}
    hms_src = hook_spec.get("hms_source") or {}
    precut_path = Path(paths.get("precut_wav_path") or "")
    if precut_path.is_file() and tl_cfg.get("precut_slices"):
        audio_path = str(precut_path)
        audio_dur_sec = float(hook_spec.get("artifacts", {}).get("precut_wav_duration_sec") or hms_src.get("trimmed_wav_duration_sec") or (cursor_frame / fps))
        audio_label = f"{pack_name} PreCut WAV"
    else:
        audio_path = str(hms_src.get("trimmed_wav") or hms_src.get("audio_input") or "")
        audio_dur_sec = float(hms_src.get("trimmed_wav_duration_sec") or (cursor_frame / fps))
        audio_label = Path(audio_path).name if audio_path else "Master Hook WAV"

    music_clips: list[dict[str, Any]] = []
    if audio_path:
        if lead_silence_sec > 0 and not (precut_path.is_file() and tl_cfg.get("precut_slices")):
            music_clips.append(_gap(lead_silence_sec * fps, fps))
        audio_samples = max(1, int(round(audio_dur_sec * sr)))
        music_clips.append(_clip(audio_label, audio_path, 0.0, float(audio_samples), float(audio_samples), sr))

    tracks_children: list[dict[str, Any]] = [_track("V1 - Shots", "Video", v1_clips)]

    # Optional V2 Brand Direction B Emblem End Sting track (strictly independent from text wordmarks)
    brand_cfg = {**default_brand_config(), **(hook_spec.get("brand") or {})}
    emblem_path = resolve_emblem_path(hook_spec)
    emblem_sting_added = False
    if brand_cfg.get("end_sting_enabled", True) and emblem_path is not None:
        sting_start = int(tc.get("start_frame") if tc.get("start_frame") is not None else cursor_frame)
        sting_frames = max(24, int(round(float(brand_cfg.get("end_sting_duration_sec", 4.0)) * fps)))
        v2_children: list[dict[str, Any]] = []
        if sting_start > 0:
            v2_children.append(_gap(float(sting_start), fps))
        sting_marker = _marker(
            "Direction B Emblem Sting",
            0.0,
            "MAGENTA",
            "Scale ~60% in Resolve Inspector above Track Title — keep strictly independent from BIZMARKE wordmark",
            fps,
        )
        v2_children.append(
            _clip(
                f"Direction B Emblem ({emblem_path.name})",
                str(emblem_path),
                0.0,
                float(sting_frames),
                float(sting_frames),
                fps,
                [sting_marker],
            )
        )
        tracks_children.append(_track("V2 - Brand Emblem Sting", "Video", v2_children))
        emblem_sting_added = True

    if has_kept_dialogue:
        tracks_children.append(_track("A1 - Kept Shot Dialogue", "Audio", a1_dialogue))
        if music_clips:
            tracks_children.append(_track("A2 - Master Hook WAV", "Audio", music_clips))
    elif music_clips:
        tracks_children.append(_track("A1 - Master Hook WAV", "Audio", music_clips))

    otio_doc = {
        "OTIO_SCHEMA": "Timeline.1",
        "metadata": {
            "project": hook_spec.get("project_name", pack_name),
            "slug": hook_spec.get("slug", pack_name),
            "brand_lane": hook_spec.get("brand_lane", "PAINLESS"),
            "fps": fps,
            "resolution": tl_cfg.get("resolution", "1280x720"),
            "generator": "DaVinci Effects Builder (dveb)",
        },
        "name": hook_spec.get("timeline_name") or f"{pack_name}_FX_Timeline",
        "global_start_time": _rt(0.0, fps),
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "metadata": {},
            "name": "tracks",
            "source_range": None,
            "effects": [],
            "markers": tl_markers,
            "enabled": True,
            "children": tracks_children,
        },
    }

    out_otio = Path(paths["otio_path"])
    write_json_atomic(out_otio, otio_doc)
    logger.info(
        "Wrote OTIO '%s': %d clip(s), %d dissolve(s), %d marker(s), %.2fs",
        out_otio,
        sum(1 for item in v1_clips if item.get("OTIO_SCHEMA") == "Clip.2"),
        transitions_added,
        len(tl_markers),
        cursor_frame / fps,
    )
    return {
        "otio_path": str(out_otio),
        "video_clips": sum(1 for item in v1_clips if item.get("OTIO_SCHEMA") == "Clip.2"),
        "transitions_added": transitions_added,
        "total_video_frames": cursor_frame,
        "total_video_sec": round(cursor_frame / fps, 3),
        "ruler_markers": len(tl_markers),
        "beat_cuts": beat_cut_summary,
        "emblem_sting_added": emblem_sting_added,
        "emblem_path": str(emblem_path) if emblem_path else "",
    }


# === 3. OPERATOR RUN SHEET GENERATOR ===


def write_run_sheet(
    hook_spec: dict[str, Any],
    drfx_info: dict[str, Any],
    otio_info: dict[str, Any],
    brand_audit: dict[str, Any] | None = None,
) -> Path:
    """Write a clean operator Shot & Effects Run Sheet markdown file into `02_resolve_bundle/`."""
    paths = hook_spec.get("paths") or {}
    pack_name = hook_spec.get("pack_name") or hook_spec.get("slug")
    tl_cfg = hook_spec.get("timeline") or {}
    fps = float(tl_cfg.get("fps", 24.0))
    tc = hook_spec.get("title_card") or {}
    brand_cfg = {**default_brand_config(), **(hook_spec.get("brand") or {})}
    audit = brand_audit or audit_brand_compliance(hook_spec)

    lines = [
        f"# {hook_spec.get('project_name', pack_name)} — Resolve Free Shot & FX Run Sheet",
        "",
        f"- **Slug:** `{hook_spec.get('slug')}`",
        f"- **Brand Lane / Preset:** `{hook_spec.get('brand_lane')}`",
        f"- **HMS Run ID:** `{hook_spec.get('hms_source', {}).get('run_id') or 'Standalone'}`",
        f"- **Timeline Standard:** `{tl_cfg.get('resolution', '1280x720')}` @ `{fps:g} fps` (`{otio_info['total_video_sec']}s`)",
        f"- **FX Bundle (`.drfx`):** `{paths.get('drfx_path')}` ({drfx_info['file_count']} macros)",
        f"- **Timeline (`.otio`):** `{paths.get('otio_path')}` ({otio_info['video_clips']} V1 clips, {otio_info.get('transitions_added', 0)} baked dissolves, {otio_info['ruler_markers']} markers)",
        f"- **Resolve Export Drop Folder:** `{paths.get('export_dir')}`",
        f"- **Colab Drive Folder:** `{win_to_colab_path(paths.get('hook_dir', ''))}`",
        "",
        "## 1. DaVinci Resolve Free Import (2 Minutes)",
        "",
        f"1. Double-click `{Path(paths.get('drfx_path', 'pack.drfx')).name}` to install macros into **Toolbox → Effects → `{pack_name}`** (and **Titles → `{pack_name}`**).",
        f"2. Open Resolve Free → **Project Settings (`Shift+9`)** → lock Timeline & Playback Frame Rate to **`{fps:g} fps`** BEFORE importing.",
        f"3. Import timeline (`Ctrl+Shift+I`) → select `{Path(paths.get('otio_path', 'timeline.otio')).name}` (check *Automatically import source clips into media pool*).",
        "4. Drag each compiled macro onto its matching shot clip below:",
        "",
        "## 2. Shot-by-Shot Effects Map",
        "",
        "| # | Shot | Duration | Active FX Modules | Hit Frames (Local) | Resolve Macro to Drop |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    for shot in hook_spec.get("shots") or []:
        idx = int(shot.get("index", 1))
        frames = int(shot.get("frames", 240))
        dur = frames / fps
        stack = shot.get("fx_stack") or {}
        active = [k for k, v in stack.items() if isinstance(v, dict) and v.get("enabled")]
        hits = shot.get("hit_frames") or []
        hit_str = ", ".join(f"f{h}" for h in hits) if hits else "—"
        macro = shot.get("compiled_effect_name") or f"{idx:02d}_Shot{idx}"
        mode_note = " *(Drop on V2 Adjustment Clip — beat-sliced)*" if (shot.get("beat_cut") or {}).get("enabled") else ""
        lines.append(
            f"| {idx} | {shot.get('name')} | {dur:.2f}s ({frames}f) | `{', '.join(active)}` | {hit_str} | `Effects > {pack_name} > {macro}`{mode_note} |"
        )

    if tc.get("enabled"):
        tc_macro = tc.get("compiled_title_name") or f"{pack_name}_TitleCard"
        lines.extend(
            [
                "",
                "## 3. End Title Card & Direction B Brand Sting",
                "",
                f"- Drag **`Titles > {pack_name} > {tc_macro}`** at frame `{tc.get('start_frame', otio_info['total_video_frames'])}` (`{float(tc.get('duration_sec', 4.0)):.1f}s`).",
                "- Use Resolve's native corner fade handles for smooth fade-in/fade-out.",
            ]
        )
        if otio_info.get("emblem_sting_added"):
            lines.append(
                f"- **Direction B Emblem Sting (`V2`):** Auto-placed `{Path(otio_info['emblem_path']).name}` on `V2` — scale ~60% in dark negative space above the title (never fuse emblem into wordmarks)."
            )
        else:
            lines.append(
                "- **Direction B Emblem Sting:** Drop `bizmarke_direction_b_emblem.png` into `G:\\My Drive\\DaVinci_Hook_Pipeline\\Brand_Assets\\` and rebuild to auto-place the standalone emblem clip on `V2`."
            )

    lines.extend(
        [
            "",
            "## 4. BIZMARKE — THE BLACK SIGNAL Brand Compliance & Provenance",
            "",
            f"- **Brand Audit Status:** `{'PASS' if audit.get('ok') else 'WARNING'}` (Lane: `{audit.get('brand_lane')}` | Crimson-active shot ratio: `{int(float(audit.get('crimson_ratio', 0.0)) * 100)}%`)",
            f"- **337 West Catalog / Suno Track ID:** `{brand_cfg.get('catalog_track_id') or 'Not linked yet'}`",
            f"- **Cover Art (1:1):** `{brand_cfg.get('cover_art_path') or 'Not linked yet'}`",
            f"- **Corner Watermark:** `{'Enabled' if brand_cfg.get('watermark_enabled') else 'Disabled'}` (Opacity `{brand_cfg.get('watermark_opacity', 0.18)}`)",
        ]
    )
    for w in audit.get("warnings") or []:
        lines.append(f"- **WARNING:** {w}")
    for info in audit.get("infos") or []:
        lines.append(f"- **Note:** {info}")

    lines.extend(
        [
            "",
            "## 5. Recommended Deliver Settings & Post-Resolve Mastering",
            "",
            f"- **For Local Fast Finish (Recommended for 1080p):** Export **QuickTime → DNxHR → DNxHR HQ** into `{paths.get('export_dir')}`, then run `dveb finish {hook_spec.get('slug')} --shorts --shorts-mode bizmarke_branded` (or click **Run Local Fast Finish** in the Web Studio UI).",
            f"- **For Colab GPU AI Upscale / Multi-Format / Whisper Captions:** Export **MP4 → NVIDIA H.265 @ 45,000–55,000 Kb/s** (fast Drive sync) or **DNxHR SQ** into `{paths.get('export_dir')}`, then run `colab/hook_master_worker.ipynb` with `HOOK_SLUG = \"{hook_spec.get('slug')}\"`.",
            "",
        ]
    )

    out_md = Path(paths["run_sheet_path"])
    return write_text_atomic(out_md, "\n".join(lines))


# === 4. END-TO-END BUNDLE ORCHESTRATOR ===


def build_hook_bundle(hook_json_path: str | Path) -> dict[str, Any]:
    """Build the complete Resolve Free bundle (optional PreCut WAV + .drfx + .otio + Run Sheet)."""
    hpath = Path(hook_json_path)
    spec = read_json(hpath)
    tl_cfg = spec.get("timeline") or {}
    paths = spec.get("paths") or {}
    artifacts = dict(spec.get("artifacts") or {})
    logger.info("Starting bundle build for hook '%s' (%s)", spec.get("slug"), hpath)

    # Optional multi-section PreCut WAV (e.g., documentary/trailer J-cuts)
    precut_slices = tl_cfg.get("precut_slices") or []
    if precut_slices:
        src_wav = spec.get("hms_source", {}).get("audio_input") or spec.get("hms_source", {}).get("trimmed_wav")
        if src_wav and Path(src_wav).is_file():
            wav_res = build_precut_wav(
                source_wav=src_wav,
                out_wav=paths["precut_wav_path"],
                slices=precut_slices,
                lead_silence_sec=float(tl_cfg.get("lead_silence_sec", 0.0)),
                sample_rate=int(tl_cfg.get("sample_rate", 44100)),
                preview_mp3=Path(paths["bundle_dir"]) / f"{spec['slug']}_PreCut_Preview.mp3",
            )
            artifacts["precut_wav"] = wav_res["output_wav"]
            artifacts["precut_wav_duration_sec"] = wav_res["duration_sec"]
            spec["artifacts"] = artifacts

    brand_audit = audit_brand_compliance(spec)
    drfx_info = build_hook_drfx(spec)
    otio_info = build_enriched_otio(spec)
    run_sheet_path = write_run_sheet(spec, drfx_info, otio_info, brand_audit=brand_audit)

    artifacts.update(
        {
            "drfx": drfx_info,
            "otio": otio_info,
            "brand_audit": brand_audit,
            "run_sheet": str(run_sheet_path),
            "built_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    spec["artifacts"] = artifacts
    spec["status"] = "bundle_built"
    spec["updated_at"] = datetime.now(timezone.utc).isoformat()
    write_json_atomic(hpath, spec)

    return {
        "slug": spec["slug"],
        "hook_json": str(hpath),
        "drfx": drfx_info,
        "otio": otio_info,
        "brand_audit": brand_audit,
        "run_sheet": str(run_sheet_path),
    }


# === 5. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for enriched OTIO generation, beat-cut slicing, and full bundle build."""
    try:
        from dveb.hms_bridge import import_folder_to_hook

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            renders = root / "renders"
            renders.mkdir()
            (renders / "shot1.mp4").write_bytes(b"v1")
            (renders / "shot2.mp4").write_bytes(b"v2")
            wav = renders / "track_trimmed.wav"
            wav.write_bytes(b"RIFFdemo")
            beats_file = renders / "track_thebeats.txt"
            beats_file.write_text(
                "\n".join(f"{t:.3f}" for t in [0.5, 1.5, 2.5, 4.0, 6.0, 8.0, 11.0, 12.0, 13.0, 14.0, 16.0, 18.0]) + "\n",
                encoding="utf-8",
            )

            pipeline = root / "Pipeline"
            spec = import_folder_to_hook(
                renders_dir=renders,
                wav_path=wav,
                slug="otio_test",
                pipeline_root=pipeline,
                preset="PAINLESS",
                beats_file=beats_file,
                probe_media_files=False,
                create_dirs=True,
            )
            # Enable beat-cut slicing on shot 2
            spec["shots"][1]["beat_cut"] = {"enabled": True, "every_n_beats": 1, "min_cut_frames": 6}
            hpath = Path(spec["paths"]["hook_json"])
            write_json_atomic(hpath, spec)

            res = build_hook_bundle(hpath)
            otio_doc = read_json(res["otio"]["otio_path"])
            assert otio_doc["OTIO_SCHEMA"] == "Timeline.1"
            v1_clips = otio_doc["tracks"]["children"][0]["children"]
            # Shot 1 (1 clip) + Shot 2 beat-sliced (> 3 clips)
            assert len(v1_clips) > 4
            assert Path(res["drfx"]["drfx_path"]).is_file()
            assert Path(res["run_sheet"]).is_file()

        print("[SELFTEST] dveb.otio_enricher: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.otio_enricher selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.otio_enricher: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb OTIO enricher and bundle builder")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
