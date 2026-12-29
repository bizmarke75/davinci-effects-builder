"""Post-Resolve local FFmpeg Master Finisher (1080p, 9:16 Shorts, 1:1 Square, LUFS audit).

Purpose:
    Convert a DaVinci Resolve Free mezzanine export (ideally `DNxHR HQ .mov`) into
    release-ready delivery masters using FFmpeg (`libx264` or `h264_nvenc`):
      - 1920x1080 Lanczos + unsharp master (+ optional Direction B corner watermark)
      - 1080x1920 9:16 Shorts (`bizmarke_branded` 70/20/10, `blur_pillar`, or `center_crop`)
      - 1080x1080 1:1 square promo
      - EBU R128 integrated LUFS & True Peak audit + JSON master report

Inputs / Outputs:
    - Reads `<pipeline_root>/Hooks/<slug>/hook.json` and the newest export in `03_resolve_export/` (or `--input`).
    - Atomically writes `.mp4` masters and `<slug>_master_report.json` under `04_masters/`
      plus an optional 1080p copy inside `local_videos_dir`.

Dependencies:
    Python 3.10+ standard library, `dveb.atomic_io`, `dveb.brand_assets`, `dveb.config`,
    `dveb.media_tools`, and `ffmpeg`/`ffprobe` on `PATH`.

CLI Usage:
    python -m dveb.master_finisher --selftest
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dveb.atomic_io import commit_temp_file, read_json, write_json_atomic
from dveb.brand_assets import (
    BRAND_NAME,
    BRAND_TAGLINE,
    BRAND_UNIVERSE,
    default_brand_config,
    ffmpeg_escape_drawtext,
    ffmpeg_escape_font_path,
    find_industrial_font_path,
    resolve_emblem_path,
    resolve_watermark_path,
)
from dveb.config import sanitize_slug
from dveb.media_tools import probe_media

logger = logging.getLogger(__name__)


# === 1. EXPORT DISCOVERY & EBU R128 LOUDNESS ===

EXPORT_EXTENSIONS = {".mov", ".mp4", ".mkv"}
# Supported mastering audio modes (all prevent double-AAC re-encoding on Shorts/Square).
AUDIO_CODEC_CHOICES = ("aac_hq", "pcm_copy", "flac", "aac_mf")


def _probe_audio_codec_name(media_path: Path) -> str:
    """Return the first audio stream codec name via ffprobe (e.g., `pcm_s24le`, `aac`), or '' if none."""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=nw=1:nk=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    codec = (proc.stdout or "").strip().lower()
    logger.debug("Probed source audio codec for %s: %r", media_path, codec)
    return codec


def find_latest_resolve_export(export_dir: str | Path) -> Path:
    """Return the most recently modified video export inside `03_resolve_export/`."""
    folder = Path(export_dir)
    if not folder.is_dir():
        raise FileNotFoundError(f"Resolve export folder not found: {folder}")
    candidates = [
        p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in EXPORT_EXTENSIONS and p.stat().st_size > 0
    ]
    if not candidates:
        raise FileNotFoundError(
            f"No Resolve export (.mov/.mp4/.mkv) found in {folder}. Export from Resolve Free first or pass --input."
        )
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def measure_loudness(media_path: str | Path) -> dict[str, Any]:
    """Run an FFmpeg EBU R128 loudness audit and parse integrated LUFS & true peak."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-i",
        str(media_path),
        "-af",
        "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]
    # FFmpeg's loudnorm filter prints its JSON summary block to stderr (not stdout).
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    stderr = proc.stderr or ""
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, flags=re.DOTALL)
    if not matches:
        return {"available": False, "raw_note": "No audio stream or loudnorm output detected."}
    try:
        data = json.loads(matches[-1])
        return {
            "available": True,
            "integrated_lufs": data.get("input_i"),
            "true_peak_dbtp": data.get("input_tp"),
            "loudness_range_lu": data.get("input_lra"),
            "threshold": data.get("input_thresh"),
        }
    except json.JSONDecodeError:
        return {"available": False, "raw_note": "Could not parse loudnorm JSON."}


# === 2. FFMPEG RENDER PIPELINES (1080P / 9:16 / 1:1) ===


def _video_codec_args(encoder: str, crf: int, preset: str) -> list[str]:
    """Return FFmpeg video codec flags for CPU `libx264` or GPU `h264_nvenc`."""
    enc = (encoder or "libx264").lower()
    if enc in ("nvenc", "h264_nvenc"):
        # p6 + CQ maps closely to libx264 slow/CRF quality while offloading encode to NVIDIA NVENC.
        return ["-c:v", "h264_nvenc", "-preset", "p6", "-cq", str(crf), "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]


def _run_ffmpeg_atomic(cmd_template: list[str], out_path: Path) -> Path:
    """Execute FFmpeg writing to a sibling temporary `.mp4` and commit atomically."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.stem}.tmp{out_path.suffix}")
    cmd = [str(tmp_path) if arg == "__OUT__" else arg for arg in cmd_template]
    try:
        logger.debug("Running FFmpeg render -> %s", out_path)
        subprocess.run(cmd, check=True)
        return commit_temp_file(tmp_path, out_path, min_bytes=1024)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _audio_codec_args(
    audio_codec: str,
    audio_bitrate: str = "384k",
    src_audio_codec: str = "",
) -> list[str]:
    """Return FFmpeg audio encoding/copy flags tailored to preserve dense metal/industrial mixes.

    - `copy`: zero-loss stream copy (used by Shorts/Square when master already has MP4-safe audio).
    - `pcm_copy`: bit-exact passthrough of Resolve's PCM inside `.mov` (re-encodes to pcm_s24le if non-PCM).
    - `flac`: lossless FLAC inside `.mp4` (`-strict -2` required by FFmpeg MP4 muxer).
    - `aac_mf`: Windows MediaFoundation AAC capped to 192k (its hard upper limit).
    - `aac_hq`: high-bitrate FFmpeg AAC (`384k` when legacy `320k` default is passed) with
      Intensity Stereo (`-aac_is 0`) and Perceptual Noise Substitution (`-aac_pns 0`) disabled
      plus a 20 kHz cutoff so wide distorted guitars and cymbals stay crisp.
    """
    norm = (audio_codec or "aac_hq").strip().lower()
    if norm == "copy":
        return ["-c:a", "copy"]
    if norm == "pcm_copy":
        if src_audio_codec.startswith("pcm_"):
            return ["-c:a", "copy"]
        return ["-c:a", "pcm_s24le"]
    if norm == "flac":
        return ["-c:a", "flac", "-strict", "-2"]
    if norm == "aac_mf":
        # Windows MediaFoundation rejects bitrates above 192k for stereo 48 kHz AAC.
        return ["-c:a", "aac_mf", "-b:a", "192k"]
    # Upgrade legacy hook.json default ("320k") automatically to 384k for aac_hq.
    br = "384k" if (norm == "aac_hq" and (audio_bitrate or "").lower() == "320k") else (audio_bitrate or "384k")
    return [
        "-c:a",
        "aac",
        "-b:a",
        br,
        "-aac_coder",
        "twoloop",
        "-aac_is",
        "0",
        "-aac_pns",
        "0",
        "-cutoff",
        "20000",
    ]


def render_1080p_master(
    src_path: Path,
    out_path: Path,
    resolution: str = "1920x1080",
    unsharp: str = "5:5:0.45:3:3:0.0",
    crf: int = 14,
    preset: str = "slow",
    audio_bitrate: str = "384k",
    encoder: str = "libx264",
    watermark_png: Path | None = None,
    watermark_opacity: float = 0.18,
    watermark_scale_pct: float = 0.085,
    audio_codec: str = "aac_hq",
    src_audio_codec: str = "",
) -> Path:
    """Transcode a Resolve master export to crisp 1080p H.264 with configurable lossless/HQ audio."""
    w, h = (int(x) for x in resolution.lower().split("x"))
    vf_parts = [f"scale={w}:{h}:flags=lanczos"]
    if unsharp and unsharp.lower() != "none":
        vf_parts.append(f"unsharp={unsharp}")

    faststart_args = ["-movflags", "+faststart"] if out_path.suffix.lower() in (".mp4", ".mov") else []
    audio_args = _audio_codec_args(audio_codec, audio_bitrate=audio_bitrate, src_audio_codec=src_audio_codec)

    use_wm = watermark_png is not None and Path(watermark_png).is_file() and Path(watermark_png).stat().st_size > 0
    if use_wm:
        wm_h = max(36, min(220, int(round(h * max(0.04, min(0.20, float(watermark_scale_pct)))))))
        wm_alpha = max(0.05, min(0.65, float(watermark_opacity)))
        fc = (
            f"[0:v]{','.join(vf_parts)}[base];"
            f"[1:v]scale=-1:{wm_h}:flags=lanczos,format=rgba,colorchannelmixer=aa={wm_alpha:.3f}[wm];"
            "[base][wm]overlay=W-w-36:H-h-36[vout]"
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(src_path),
            "-i",
            str(watermark_png),
            "-filter_complex",
            fc,
            "-map",
            "[vout]",
            "-map",
            "0:a?",
            *_video_codec_args(encoder, crf, preset),
            *faststart_args,
            *audio_args,
            "__OUT__",
        ]
    else:
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(src_path),
            "-vf",
            ",".join(vf_parts),
            *_video_codec_args(encoder, crf, preset),
            *faststart_args,
            *audio_args,
            "__OUT__",
        ]
    return _run_ffmpeg_atomic(cmd, out_path)


def render_vertical_shorts(
    src_path: Path,
    out_path: Path,
    mode: str = "blur_pillar",
    crf: int = 15,
    preset: str = "slow",
    audio_bitrate: str = "384k",
    encoder: str = "libx264",
    brand_title: str = "",
    artist_wordmark: str = BRAND_NAME,
    universe_subtitle: str = BRAND_UNIVERSE,
    tagline: str = BRAND_TAGLINE,
    emblem_png: Path | None = None,
    audio_codec: str = "aac_hq",
) -> Path:
    """Render a 1080x1920 9:16 Shorts/Reels/TikTok hook master (`blur_pillar`, `center_crop`, or `bizmarke_branded`)."""
    norm_mode = (mode or "blur_pillar").lower()
    faststart_args = ["-movflags", "+faststart"] if out_path.suffix.lower() in (".mp4", ".mov") else []
    audio_args = _audio_codec_args(audio_codec, audio_bitrate=audio_bitrate)
    if norm_mode == "bizmarke_branded":
        font_path = find_industrial_font_path()
        font_opt = f"fontfile='{ffmpeg_escape_font_path(font_path)}':" if font_path else ""
        t_artist = ffmpeg_escape_drawtext(artist_wordmark or BRAND_NAME)
        t_univ = ffmpeg_escape_drawtext(universe_subtitle or BRAND_UNIVERSE)
        t_title = ffmpeg_escape_drawtext((brand_title or "THE BLACK SIGNAL").upper())
        t_tag = ffmpeg_escape_drawtext(tagline or BRAND_TAGLINE)

        has_emblem = emblem_png is not None and Path(emblem_png).is_file() and Path(emblem_png).stat().st_size > 0
        # 70/20/10 BIZMARKE 9:16 layout: #080808 foundation, centered uncropped 16:9 (1080x608 at y=656),
        # and 4px #BC151D crimson rules at y=652/y=1264 separating header/footer lockups.
        if has_emblem:
            fc = (
                "color=c=0x080808:s=1080x1920:r=24[canvas];"
                "[0:v]scale=1080:608:force_original_aspect_ratio=decrease:flags=lanczos,"
                "pad=1080:608:(ow-iw)/2:(oh-ih)/2:color=0x000000,unsharp=5:5:0.40:3:3:0.0[fg];"
                "[1:v]scale=-1:168:flags=lanczos,format=rgba[emb];"
                "[canvas][fg]overlay=0:656:shortest=1[s1];"
                "[s1][emb]overlay=(W-w)/2:118[s2];"
                "[s2]"
                "drawbox=x=0:y=652:w=1080:h=4:color=0xBC151D:t=fill,"
                "drawbox=x=0:y=1264:w=1080:h=4:color=0xBC151D:t=fill,"
                f"drawtext={font_opt}text='{t_artist}':fontcolor=0xD6D0C5:fontsize=72:x=(w-text_w)/2:y=328,"
                f"drawtext={font_opt}text='{t_univ}':fontcolor=0xD6D0C5:fontsize=30:x=(w-text_w)/2:y=416,"
                f"drawtext={font_opt}text='{t_title}':fontcolor=0xD6D0C5:fontsize=56:x=(w-text_w)/2:y=1390,"
                "drawbox=x=390:y=1470:w=300:h=3:color=0xBC151D:t=fill,"
                f"drawtext={font_opt}text='{t_tag}':fontcolor=0x8A867E:fontsize=24:x=(w-text_w)/2:y=1500"
                "[vout]"
            )
            inputs = ["-i", str(src_path), "-i", str(emblem_png)]
        else:
            fc = (
                "color=c=0x080808:s=1080x1920:r=24[canvas];"
                "[0:v]scale=1080:608:force_original_aspect_ratio=decrease:flags=lanczos,"
                "pad=1080:608:(ow-iw)/2:(oh-ih)/2:color=0x000000,unsharp=5:5:0.40:3:3:0.0[fg];"
                "[canvas][fg]overlay=0:656:shortest=1[s1];"
                "[s1]"
                "drawbox=x=0:y=652:w=1080:h=4:color=0xBC151D:t=fill,"
                "drawbox=x=0:y=1264:w=1080:h=4:color=0xBC151D:t=fill,"
                f"drawtext={font_opt}text='{t_artist}':fontcolor=0xD6D0C5:fontsize=84:x=(w-text_w)/2:y=235,"
                f"drawtext={font_opt}text='{t_univ}':fontcolor=0xD6D0C5:fontsize=34:x=(w-text_w)/2:y=338,"
                "drawbox=x=390:y=402:w=300:h=4:color=0xBC151D:t=fill,"
                f"drawtext={font_opt}text='{t_title}':fontcolor=0xD6D0C5:fontsize=58:x=(w-text_w)/2:y=1390,"
                "drawbox=x=390:y=1472:w=300:h=3:color=0xBC151D:t=fill,"
                f"drawtext={font_opt}text='{t_tag}':fontcolor=0x8A867E:fontsize=24:x=(w-text_w)/2:y=1502"
                "[vout]"
            )
            inputs = ["-i", str(src_path)]

        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            *inputs,
            "-filter_complex",
            fc,
            "-map",
            "[vout]",
            "-map",
            "0:a?",
            *_video_codec_args(encoder, crf, preset),
            *faststart_args,
            *audio_args,
            "__OUT__",
        ]
        return _run_ffmpeg_atomic(cmd, out_path)

    if norm_mode == "center_crop":
        filter_args = ["-vf", "scale=-2:1920:flags=lanczos,crop=1080:1920,unsharp=5:5:0.35:3:3:0.0"]
    else:
        # Dark blurred full-bleed backdrop + centered crisp 16:9 frame (preserves full horizontal framing)
        fc = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:6,eq=brightness=-0.16:saturation=0.85[bgo];"
            "[fg]scale=1080:-2:flags=lanczos,unsharp=5:5:0.40:3:3:0.0[fgo];"
            "[bgo][fgo]overlay=(W-w)/2:(H-h)/2[vout]"
        )
        filter_args = ["-filter_complex", fc, "-map", "[vout]", "-map", "0:a?"]

    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src_path),
        *filter_args,
        *_video_codec_args(encoder, crf, preset),
        *faststart_args,
        *audio_args,
        "__OUT__",
    ]
    return _run_ffmpeg_atomic(cmd, out_path)


def render_square_promo(
    src_path: Path,
    out_path: Path,
    crf: int = 15,
    preset: str = "slow",
    audio_bitrate: str = "384k",
    encoder: str = "libx264",
    audio_codec: str = "aac_hq",
) -> Path:
    """Render a 1080x1080 1:1 feed promo master with clean center crop."""
    faststart_args = ["-movflags", "+faststart"] if out_path.suffix.lower() in (".mp4", ".mov") else []
    audio_args = _audio_codec_args(audio_codec, audio_bitrate=audio_bitrate)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src_path),
        "-vf",
        "scale=1080:1080:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:1080,unsharp=5:5:0.35:3:3:0.0",
        *_video_codec_args(encoder, crf, preset),
        *faststart_args,
        *audio_args,
        "__OUT__",
    ]
    return _run_ffmpeg_atomic(cmd, out_path)


# === 3. MASTERING ORCHESTRATOR ===


def finish_hook_master(
    hook_json_path: str | Path,
    input_export: str | Path | None = None,
    make_shorts: bool = False,
    make_square: bool = False,
    shorts_mode: str | None = None,
    copy_to_videos: bool | None = None,
    videos_dir: str | Path | None = None,
    encoder: str = "libx264",
    crf_override: int | None = None,
    apply_watermark: bool | None = None,
    audio_codec: str | None = None,
) -> dict[str, Any]:
    """Run local post-Resolve mastering for a hook, saving outputs to `04_masters/`."""
    hpath = Path(hook_json_path)
    spec = read_json(hpath)
    paths = spec.get("paths") or {}
    mcfg = spec.get("mastering") or {}
    brand_cfg = {**default_brand_config(), **(spec.get("brand") or {})}
    tc = spec.get("title_card") or {}

    src = Path(input_export).expanduser() if input_export else find_latest_resolve_export(paths["export_dir"])
    if not src.is_file():
        raise FileNotFoundError(f"Resolve export file not found: {src}")

    masters_dir = Path(paths["masters_dir"])
    masters_dir.mkdir(parents=True, exist_ok=True)
    slug = sanitize_slug(spec.get("slug") or hpath.parent.name)
    crf = int(crf_override if crf_override is not None else mcfg.get("local_crf", 14))
    preset = str(mcfg.get("local_preset", "slow"))
    target_res = str(mcfg.get("target_resolution", "1920x1080"))
    unsharp = str(mcfg.get("unsharp", "5:5:0.45:3:3:0.0"))
    audio_br = str(mcfg.get("audio_bitrate", "384k"))
    s_mode = shorts_mode or str(mcfg.get("shorts_mode", "bizmarke_branded"))

    a_codec = str(audio_codec or mcfg.get("audio_codec") or "aac_hq").strip().lower()
    if a_codec not in AUDIO_CODEC_CHOICES:
        raise ValueError(f"Unsupported audio_codec '{a_codec}'. Expected one of: {', '.join(AUDIO_CODEC_CHOICES)}")
    src_acodec = _probe_audio_codec_name(src)

    want_wm = bool(brand_cfg.get("watermark_enabled", False)) if apply_watermark is None else bool(apply_watermark)
    wm_path = resolve_watermark_path(spec) if want_wm else None
    emblem_path = resolve_emblem_path(spec)

    logger.info(
        "Mastering hook '%s' from %s (encoder=%s, crf=%d, audio_codec=%s, src_audio=%s, shorts=%s, square=%s)",
        slug,
        src,
        encoder,
        crf,
        a_codec,
        src_acodec or "none",
        make_shorts,
        make_square,
    )
    loudness = measure_loudness(src)

    # Raw 24-bit PCM requires QuickTime `.mov`; FLAC & AAC mux cleanly inside `.mp4`.
    master_ext = ".mov" if a_codec == "pcm_copy" else ".mp4"
    master_1080 = masters_dir / f"{slug}_1080p_Master{master_ext}"
    render_1080p_master(
        src_path=src,
        out_path=master_1080,
        resolution=target_res,
        unsharp=unsharp,
        crf=crf,
        preset=preset,
        audio_bitrate=audio_br,
        encoder=encoder,
        watermark_png=wm_path,
        watermark_opacity=float(brand_cfg.get("watermark_opacity", 0.18)),
        watermark_scale_pct=float(brand_cfg.get("watermark_scale_pct", 0.085)),
        audio_codec=a_codec,
        src_audio_codec=src_acodec,
    )
    outputs: dict[str, Any] = {
        "master_1080p": {
            "path": str(master_1080),
            "bytes": master_1080.stat().st_size,
            "audio_codec_used": a_codec,
            "watermark_applied": wm_path is not None,
            "probe": probe_media(master_1080),
        }
    }

    # Prevent double-AAC re-encoding: when master_1080 holds lossless PCM (`.mov`), encode
    # Shorts/Square MP4s ONCE with aac_hq; otherwise stream-copy audio straight from master_1080.
    derived_acodec = "aac_hq" if a_codec == "pcm_copy" else "copy"

    if make_shorts:
        shorts_out = masters_dir / f"{slug}_9x16_Shorts.mp4"
        render_vertical_shorts(
            src_path=master_1080,
            out_path=shorts_out,
            mode=s_mode,
            crf=min(18, crf + 1),
            preset=preset,
            audio_bitrate=audio_br,
            encoder=encoder,
            brand_title=str(tc.get("title") or spec.get("project_name") or slug),
            artist_wordmark=str(brand_cfg.get("artist_wordmark") or BRAND_NAME),
            universe_subtitle=str(brand_cfg.get("universe_subtitle") or BRAND_UNIVERSE),
            tagline=str(brand_cfg.get("tagline") or BRAND_TAGLINE),
            emblem_png=emblem_path,
            audio_codec=derived_acodec,
        )
        outputs["shorts_9x16"] = {
            "path": str(shorts_out),
            "mode": s_mode,
            "audio_codec_used": derived_acodec,
            "emblem_embedded": bool(s_mode == "bizmarke_branded" and emblem_path is not None),
            "bytes": shorts_out.stat().st_size,
            "probe": probe_media(shorts_out),
        }

    if make_square:
        square_out = masters_dir / f"{slug}_1x1_Square.mp4"
        render_square_promo(
            src_path=master_1080,
            out_path=square_out,
            crf=min(18, crf + 1),
            preset=preset,
            audio_bitrate=audio_br,
            encoder=encoder,
            audio_codec=derived_acodec,
        )
        outputs["square_1x1"] = {
            "path": str(square_out),
            "audio_codec_used": derived_acodec,
            "bytes": square_out.stat().st_size,
            "probe": probe_media(square_out),
        }

    do_copy = bool(mcfg.get("copy_to_videos_dir", True)) if copy_to_videos is None else bool(copy_to_videos)
    copied_path: str | None = None
    if do_copy and videos_dir:
        vdir = Path(videos_dir).expanduser()
        vdir.mkdir(parents=True, exist_ok=True)
        dst_video = vdir / master_1080.name
        # Preserve output extension (.mov or .mp4) on sibling temp file for atomic copy.
        tmp_copy = dst_video.with_name(f".{dst_video.stem}.tmp{dst_video.suffix}")
        try:
            shutil.copy2(master_1080, tmp_copy)
            commit_temp_file(tmp_copy, dst_video, min_bytes=1024)
            copied_path = str(dst_video)
        except Exception:
            tmp_copy.unlink(missing_ok=True)
            raise

    report = {
        "slug": slug,
        "source_export": str(src),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "encoder": encoder,
        "crf": crf,
        "audio_codec": a_codec,
        "loudness": loudness,
        "outputs": outputs,
        "copied_to_videos": copied_path,
    }
    report_path = masters_dir / f"{slug}_master_report.json"
    write_json_atomic(report_path, report)

    spec.setdefault("artifacts", {})["local_master"] = report
    spec["status"] = "mastered"
    spec["updated_at"] = datetime.now(timezone.utc).isoformat()
    write_json_atomic(hpath, spec)
    return report


# === 4. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests using a tiny 1-second synthetic FFmpeg clip."""
    try:
        # Verify audio codec helper flags (no Intensity Stereo / PNS on aac_hq, caps aac_mf at 192k).
        assert _audio_codec_args("copy") == ["-c:a", "copy"]
        assert _audio_codec_args("pcm_copy", src_audio_codec="pcm_s24le") == ["-c:a", "copy"]
        assert _audio_codec_args("pcm_copy", src_audio_codec="aac") == ["-c:a", "pcm_s24le"]
        assert _audio_codec_args("flac") == ["-c:a", "flac", "-strict", "-2"]
        assert _audio_codec_args("aac_mf", "320k") == ["-c:a", "aac_mf", "-b:a", "192k"]
        hq_args = _audio_codec_args("aac_hq", "320k")
        assert "384k" in hq_args and "-aac_is" in hq_args and "-aac_pns" in hq_args

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            export_dir = root / "03_resolve_export"
            masters_dir = root / "04_masters"
            videos_dir = root / "Videos"
            export_dir.mkdir()
            masters_dir.mkdir()
            src_clip = export_dir / "resolve_export.mov"

            # Generate a 1s synthetic 720p24 clip + 440Hz tone via FFmpeg
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=duration=1:size=1280x720:rate=24",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1:sample_rate=48000",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(src_clip),
                ],
                check=True,
            )

            # Generate a tiny transparent PNG emblem via FFmpeg for watermark & branded 9:16 test
            brand_dir = root / "Brand_Assets"
            brand_dir.mkdir()
            emblem_png = brand_dir / "bizmarke_direction_b_emblem.png"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0xD6D0C5@0.9:s=128x128:d=1",
                    "-frames:v",
                    "1",
                    str(emblem_png),
                ],
                check=True,
            )

            hook_dir = root / "Hooks" / "selftest_hook"
            hook_dir.mkdir(parents=True)
            hook_json = hook_dir / "hook.json"
            write_json_atomic(
                hook_json,
                {
                    "slug": "selftest_hook",
                    "project_name": "BROKEN SIGNAL",
                    "title_card": {"title": "BROKEN SIGNAL"},
                    "brand": {
                        "emblem_path": str(emblem_png),
                        "watermark_enabled": True,
                        "watermark_opacity": 0.2,
                    },
                    "paths": {
                        "hook_dir": str(hook_dir),
                        "export_dir": str(export_dir),
                        "masters_dir": str(masters_dir),
                    },
                    "mastering": {
                        "local_crf": 23,
                        "local_preset": "ultrafast",
                        "target_resolution": "1920x1080",
                        "unsharp": "5:5:0.45:3:3:0.0",
                        "audio_bitrate": "192k",
                        "shorts_mode": "bizmarke_branded",
                        "copy_to_videos_dir": True,
                    },
                },
            )

            report = finish_hook_master(
                hook_json_path=hook_json,
                make_shorts=True,
                make_square=True,
                copy_to_videos=True,
                videos_dir=videos_dir,
            )
            assert report["loudness"]["available"] is True
            assert report["outputs"]["master_1080p"]["watermark_applied"] is True
            assert report["outputs"]["master_1080p"]["probe"]["width"] == 1920
            assert report["outputs"]["shorts_9x16"]["emblem_embedded"] is True
            assert report["outputs"]["shorts_9x16"]["probe"]["width"] == 1080
            assert report["outputs"]["shorts_9x16"]["probe"]["height"] == 1920
            assert report["outputs"]["square_1x1"]["probe"]["width"] == 1080
            assert report["outputs"]["square_1x1"]["probe"]["height"] == 1080
            assert Path(report["copied_to_videos"]).is_file()

        print("[SELFTEST] dveb.master_finisher: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.master_finisher selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.master_finisher: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb post-Resolve FFmpeg master finisher")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
