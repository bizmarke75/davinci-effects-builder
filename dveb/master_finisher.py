"""Post-Resolve local FFmpeg Master Finisher (1080p Lanczos+unsharp, 9:16 Shorts, 1:1 Square, LUFS audit)."""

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
from dveb.config import sanitize_slug
from dveb.media_tools import probe_media

logger = logging.getLogger(__name__)

EXPORT_EXTENSIONS = {".mov", ".mp4", ".mkv"}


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


def _video_codec_args(encoder: str, crf: int, preset: str) -> list[str]:
    enc = (encoder or "libx264").lower()
    if enc in ("nvenc", "h264_nvenc"):
        return ["-c:v", "h264_nvenc", "-preset", "p6", "-cq", str(crf), "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]


def _run_ffmpeg_atomic(cmd_template: list[str], out_path: Path) -> Path:
    """Execute FFmpeg writing to a sibling temporary `.mp4` and commit atomically."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.stem}.tmp{out_path.suffix}")
    cmd = [str(tmp_path) if arg == "__OUT__" else arg for arg in cmd_template]
    try:
        subprocess.run(cmd, check=True)
        return commit_temp_file(tmp_path, out_path, min_bytes=1024)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def render_1080p_master(
    src_path: Path,
    out_path: Path,
    resolution: str = "1920x1080",
    unsharp: str = "5:5:0.45:3:3:0.0",
    crf: int = 14,
    preset: str = "slow",
    audio_bitrate: str = "320k",
    encoder: str = "libx264",
) -> Path:
    """Transcode a Resolve master export to crisp Lanczos+unsharp 1080p H.264 + 320k AAC."""
    w, h = (int(x) for x in resolution.lower().split("x"))
    vf_parts = [f"scale={w}:{h}:flags=lanczos"]
    if unsharp and unsharp.lower() != "none":
        vf_parts.append(f"unsharp={unsharp}")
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
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-b:a",
        audio_bitrate,
        "__OUT__",
    ]
    return _run_ffmpeg_atomic(cmd, out_path)


def render_vertical_shorts(
    src_path: Path,
    out_path: Path,
    mode: str = "blur_pillar",
    crf: int = 15,
    preset: str = "slow",
    audio_bitrate: str = "320k",
    encoder: str = "libx264",
) -> Path:
    """Render a 1080x1920 9:16 Shorts/Reels/TikTok hook master from a 16:9 master."""
    if (mode or "blur_pillar").lower() == "center_crop":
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
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-b:a",
        audio_bitrate,
        "__OUT__",
    ]
    return _run_ffmpeg_atomic(cmd, out_path)


def render_square_promo(
    src_path: Path,
    out_path: Path,
    crf: int = 15,
    preset: str = "slow",
    audio_bitrate: str = "320k",
    encoder: str = "libx264",
) -> Path:
    """Render a 1080x1080 1:1 feed promo master with clean center crop."""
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
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-b:a",
        audio_bitrate,
        "__OUT__",
    ]
    return _run_ffmpeg_atomic(cmd, out_path)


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
) -> dict[str, Any]:
    """Run local post-Resolve mastering for a hook, saving outputs to `04_masters/`."""
    hpath = Path(hook_json_path)
    spec = read_json(hpath)
    paths = spec.get("paths") or {}
    mcfg = spec.get("mastering") or {}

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
    audio_br = str(mcfg.get("audio_bitrate", "320k"))
    s_mode = shorts_mode or str(mcfg.get("shorts_mode", "blur_pillar"))

    loudness = measure_loudness(src)

    master_1080 = masters_dir / f"{slug}_1080p_Master.mp4"
    render_1080p_master(
        src_path=src,
        out_path=master_1080,
        resolution=target_res,
        unsharp=unsharp,
        crf=crf,
        preset=preset,
        audio_bitrate=audio_br,
        encoder=encoder,
    )
    outputs: dict[str, Any] = {
        "master_1080p": {
            "path": str(master_1080),
            "bytes": master_1080.stat().st_size,
            "probe": probe_media(master_1080),
        }
    }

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
        )
        outputs["shorts_9x16"] = {
            "path": str(shorts_out),
            "mode": s_mode,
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
        )
        outputs["square_1x1"] = {
            "path": str(square_out),
            "bytes": square_out.stat().st_size,
            "probe": probe_media(square_out),
        }

    do_copy = bool(mcfg.get("copy_to_videos_dir", True)) if copy_to_videos is None else bool(copy_to_videos)
    copied_path: str | None = None
    if do_copy and videos_dir:
        vdir = Path(videos_dir).expanduser()
        vdir.mkdir(parents=True, exist_ok=True)
        dst_video = vdir / master_1080.name
        tmp_copy = dst_video.with_name(f".{dst_video.stem}.tmp.mp4")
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


def run_selftest() -> bool:
    """Run isolated self-tests using a tiny 1-second synthetic FFmpeg clip."""
    try:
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

            hook_json = root / "hook.json"
            write_json_atomic(
                hook_json,
                {
                    "slug": "selftest_hook",
                    "paths": {
                        "export_dir": str(export_dir),
                        "masters_dir": str(masters_dir),
                    },
                    "mastering": {
                        "local_crf": 23,
                        "local_preset": "ultrafast",
                        "target_resolution": "1920x1080",
                        "unsharp": "5:5:0.45:3:3:0.0",
                        "audio_bitrate": "192k",
                        "shorts_mode": "blur_pillar",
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
            assert report["outputs"]["master_1080p"]["probe"]["width"] == 1920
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
