"""Media probing, 16/24/32-bit WAV RMS scanning, contact sheets, and lossless pre-cut WAV builder.

Purpose:
    Inspect video/audio streams via `ffprobe`, compute timestamped RMS energy windows
    from uncompressed PCM WAV files (including 24-bit HMS outputs), generate 1-fps
    contact sheets for visual highlight QA, and assemble atomic pre-cut WAVs with
    optional lead silence, J-cut fades, crossfades, and MP3 ear-check previews.

Inputs / Outputs:
    - Input video/audio paths and JSON slice specs (`start`, `end`, `fade_in`, `fade_out`, `crossfade_in`).
    - Outputs normalized metadata dicts, RMS rows, contact-sheet JPG paths, or committed WAV/MP3 files.

Dependencies:
    Python 3.10+ standard library, `dveb.atomic_io`, and `ffmpeg` / `ffprobe` on `PATH`.

CLI Usage:
    python -m dveb.media_tools --selftest
"""

from __future__ import annotations

import json
import logging
import math
import struct
import subprocess
import tempfile
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

from dveb.atomic_io import commit_temp_file

logger = logging.getLogger(__name__)


# === 1. CONFIGURATION ===

FFPROBE_TIMEOUT_SECONDS = 30.0


# === 2. FFPROBE MEDIA INSPECTION ===


def probe_media(path: str | Path, timeout: float = FFPROBE_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Return validated ffprobe stream metadata for video or audio files.

    Raises:
        FileNotFoundError: If the media file or `ffprobe` binary is missing.
        ValueError: If the media file is 0 bytes.
        TimeoutError: If `ffprobe` exceeds `timeout` seconds.
    """
    media_path = Path(path)
    if not media_path.is_file():
        raise FileNotFoundError(f"Media file not found: {media_path}")
    if media_path.stat().st_size <= 0:
        raise ValueError(f"Media file is empty (0 bytes): {media_path}")

    command = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(media_path),
    ]
    try:
        logger.debug("Probing media via ffprobe: %s (timeout=%.1fs)", media_path, timeout)
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            "ffprobe was not found on PATH. Install FFmpeg/ffprobe and add it to PATH."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"ffprobe timed out after {timeout:.0f}s for {media_path}") from exc

    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def as_float(val: Any, default: float) -> float:
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def as_int(val: Any, default: int) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    # Fall back from container duration to stream-level duration because some raw/MKV files
    # omit format.duration or report 0.
    duration = as_float(data.get("format", {}).get("duration"), 0.0)
    if duration <= 0.0 and video:
        duration = as_float(video.get("duration"), 0.0)
    if duration <= 0.0 and audio:
        duration = as_float(audio.get("duration"), 0.0)

    width = as_int(video.get("width"), 0) if video else 0
    height = as_int(video.get("height"), 0) if video else 0
    fps_str: str | None = None
    fps_float = 24.0
    if video:
        # Prefer avg_frame_rate (true playback rate) and fall back to r_frame_rate (timebase guess)
        # when a container lacks avg_frame_rate or reports "0/0".
        for candidate in (video.get("avg_frame_rate"), video.get("r_frame_rate")):
            if not candidate:
                continue
            try:
                frac = Fraction(str(candidate))
                if frac > 0:
                    fps_str = str(candidate)
                    fps_float = float(frac)
                    break
            except (ValueError, ZeroDivisionError):
                continue

    # Estimate frame count from duration * fps if the container header omits nb_frames.
    nb_frames = as_int(video.get("nb_frames"), 0) if video else 0
    if nb_frames <= 0 and video and duration > 0.0:
        nb_frames = max(1, int(round(duration * fps_float)))

    sample_rate = as_int(audio.get("sample_rate"), 44100) if audio else 44100
    if sample_rate <= 0:
        sample_rate = 44100
    channels = as_int(audio.get("channels"), 2) if audio else 2
    if channels <= 0:
        channels = 2

    return {
        "path": str(media_path),
        "exists": True,
        "width": width,
        "height": height,
        "fps_fraction": fps_str or "24/1",
        "fps": round(fps_float, 6),
        "frames": nb_frames,
        "duration": round(duration, 6) if duration > 0 else 0.0,
        "sample_rate": sample_rate,
        "channels": channels,
        "has_video": video is not None,
        "has_audio": audio is not None,
    }


def safe_probe(path: str | Path) -> dict[str, Any]:
    """Probe media without raising, returning a consistent fallback record on failure."""
    try:
        return probe_media(path)
    except Exception as exc:
        logger.warning("safe_probe failed for %s: %s", path, exc)
        return {
            "path": str(path),
            "exists": False,
            "width": 0,
            "height": 0,
            "fps_fraction": "24/1",
            "fps": 24.0,
            "frames": 0,
            "duration": 0.0,
            "sample_rate": 44100,
            "channels": 2,
            "has_video": False,
            "has_audio": False,
            "error": str(exc),
        }


# === 3. WAV PCM RMS DSP SCANNER ===


def _decode_pcm_rms_db(raw: bytes, sampwidth: int) -> float:
    """Compute RMS dBFS for 16-bit, 24-bit, or 32-bit signed little-endian PCM bytes."""
    if not raw or sampwidth not in (2, 3, 4):
        return -96.0
    count = len(raw) // sampwidth
    if count <= 0:
        return -96.0

    # Decode each PCM width against its signed full-scale denominator (2^(bits-1)).
    if sampwidth == 2:
        samples = struct.unpack(f"<{count}h", raw[: count * 2])
        scale = 32768.0
        sq_sum = sum(float(s) * float(s) for s in samples)
    elif sampwidth == 3:
        # Python's struct module has no native 24-bit integer code, so unpack 3-byte slices manually.
        scale = 8388608.0
        sq_sum = 0.0
        for idx in range(0, count * 3, 3):
            val = int.from_bytes(raw[idx : idx + 3], byteorder="little", signed=True)
            sq_sum += float(val) * float(val)
    else:
        samples = struct.unpack(f"<{count}i", raw[: count * 4])
        scale = 2147483648.0
        sq_sum = sum(float(s) * float(s) for s in samples)

    # Add a tiny 1e-9 noise floor epsilon so digital silence never triggers math.log10(0).
    rms = math.sqrt(sq_sum / count) / scale
    return round(20.0 * math.log10(rms + 1e-9), 2)


def scan_wav_rms(
    wav_path: str | Path,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    step_sec: float = 0.25,
) -> list[dict[str, Any]]:
    """Scan a 16/24/32-bit PCM WAV file into timestamped RMS dB windows."""
    target = Path(wav_path)
    if not target.is_file():
        raise FileNotFoundError(f"WAV file not found: {target}")
    if step_sec <= 0:
        raise ValueError("step_sec must be positive")

    rows: list[dict[str, Any]] = []
    with wave.open(str(target), "rb") as wf:
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        total_sec = wf.getnframes() / float(sr)
        t0 = max(0.0, float(start_sec))
        t1 = min(total_sec, float(end_sec) if end_sec is not None else total_sec)
        logger.debug("Scanning WAV RMS: %s (%.2f..%.2fs, step=%.2fs, %d-bit @ %d Hz)", target, t0, t1, step_sec, sw * 8, sr)
        t = t0
        while t < t1:
            # Clamp frame position inside valid range so rounding near EOF never raises wave.Error.
            wf.setpos(min(wf.getnframes() - 1, int(t * sr)))
            raw = wf.readframes(max(1, int(step_sec * sr)))
            if not raw:
                break
            db = _decode_pcm_rms_db(raw, sw)
            rows.append({"time_sec": round(t, 3), "rms_db": db})
            t += step_sec
    return rows


# === 4. CONTACT SHEETS & LOSSLESS PRE-CUT WAV ===


def extract_contact_sheets(
    shots: list[str | Path],
    out_dir: str | Path,
    cols: int = 4,
    rows: int = 3,
) -> list[Path]:
    """Generate 1-fps timestamped JPG contact sheets for visual shot inspection."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for idx, shot in enumerate(shots, start=1):
        sp = Path(shot)
        if not sp.is_file():
            raise FileNotFoundError(f"Shot file not found: {sp}")
        grid = out / f"shot{idx}_grid.jpg"
        tmp_grid = out / f".shot{idx}_grid.tmp.jpg"
        try:
            logger.debug("Extracting %dx%d contact sheet for shot %d: %s", cols, rows, idx, sp)
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(sp),
                    "-vf",
                    (
                        "fps=1,scale=480:-1,"
                        "drawtext=text='%{pts\\:hms}':x=10:y=10:fontsize=20:"
                        "fontcolor=yellow:box=1:boxcolor=black@0.6,"
                        f"tile={cols}x{rows}"
                    ),
                    str(tmp_grid),
                ],
                check=True,
            )
            commit_temp_file(tmp_grid, grid, min_bytes=128)
            outputs.append(grid)
        except Exception:
            tmp_grid.unlink(missing_ok=True)
            raise
    return outputs


def build_precut_wav(
    source_wav: str | Path,
    out_wav: str | Path,
    slices: list[dict[str, Any]],
    lead_silence_sec: float = 0.0,
    sample_rate: int = 44100,
    preview_mp3: str | Path | None = None,
) -> dict[str, Any]:
    """Assemble a lossless stereo pre-cut WAV from timed slices with J-cuts and crossfades."""
    src = Path(source_wav)
    if not src.is_file():
        raise FileNotFoundError(f"Source WAV not found: {src}")
    if not slices:
        raise ValueError("At least one audio slice is required to build a pre-cut WAV.")

    target = Path(out_wav)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = target.with_name(f".{target.stem}.tmp.wav")

    # Build one FFmpeg trim+fade chain per slice; input [0:a] is synthetic silence (anullsrc)
    # and input [1:a] is the master source WAV.
    filters: list[str] = []
    labels: list[tuple[str, float]] = []
    for i, sl in enumerate(slices):
        st = float(sl["start"])
        en = float(sl["end"])
        if en <= st:
            raise ValueError(f"Slice {i} has end ({en}) <= start ({st})")
        dur = en - st
        chain = [f"[1:a]atrim=start={st:.3f}:end={en:.3f}", "asetpts=PTS-STARTPTS"]
        fade_in = float(sl.get("fade_in", 0.0))
        if fade_in > 0:
            curve = str(sl.get("fade_in_curve", "tri"))
            chain.append(f"afade=t=in:st=0:d={fade_in:.3f}:curve={curve}")
        fade_out = float(sl.get("fade_out", 0.0))
        if fade_out > 0:
            chain.append(f"afade=t=out:st={max(0.0, dur - fade_out):.3f}:d={fade_out:.3f}")
        lbl = f"s{i}"
        filters.append(",".join(chain) + f"[{lbl}]")
        labels.append((lbl, float(sl.get("crossfade_in", 0.0))))

    # Prepend leading silence when keeping dialogue/intro shots clean before a musical J-cut.
    if lead_silence_sec > 0:
        cur = "a0"
        filters.append(f"[0:a][{labels[0][0]}]concat=n=2:v=0:a=1[{cur}]")
    else:
        cur = labels[0][0]

    # Join subsequent slices with triangular crossfade when requested, otherwise hard concat.
    for idx in range(1, len(labels)):
        nxt, xfade = labels[idx]
        out_lbl = f"m{idx}"
        if xfade > 0:
            filters.append(f"[{cur}][{nxt}]acrossfade=d={xfade:.3f}:c1=tri:c2=tri[{out_lbl}]")
        else:
            filters.append(f"[{cur}][{nxt}]concat=n=2:v=0:a=1[{out_lbl}]")
        cur = out_lbl

    cmd = ["ffmpeg", "-y", "-v", "error"]
    null_dur = lead_silence_sec if lead_silence_sec > 0 else 0.01
    cmd += ["-f", "lavfi", "-t", f"{null_dur:.3f}", "-i", f"anullsrc=r={sample_rate}:cl=stereo"]
    cmd += [
        "-i",
        str(src),
        "-filter_complex",
        "; ".join(filters),
        "-map",
        f"[{cur}]",
        "-c:a",
        "pcm_s16le",
        "-ar",
        str(sample_rate),
        "-ac",
        "2",
        str(tmp_wav),
    ]
    try:
        logger.info("Building pre-cut WAV (%d slice(s), lead_silence=%.2fs): %s", len(slices), lead_silence_sec, target)
        subprocess.run(cmd, check=True)
        commit_temp_file(tmp_wav, target, min_bytes=44)
    except Exception:
        tmp_wav.unlink(missing_ok=True)
        raise

    meta = probe_media(target)
    result: dict[str, Any] = {
        "output_wav": str(target),
        "duration_sec": meta["duration"],
        "sample_rate": meta["sample_rate"],
        "channels": meta["channels"],
    }

    # Optional compact 64 kbps mono MP3 preview for fast ear-checking across splice points.
    if preview_mp3 is not None:
        prev = Path(preview_mp3)
        prev.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp3 = prev.with_name(f".{prev.stem}.tmp.mp3")
        ss = max(0.0, lead_silence_sec - 1.5)
        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(target),
                    "-ss",
                    f"{ss:.2f}",
                    "-ac",
                    "1",
                    "-ar",
                    "22050",
                    "-b:a",
                    "64k",
                    str(tmp_mp3),
                ],
                check=True,
            )
            commit_temp_file(tmp_mp3, prev, min_bytes=64)
            result["preview_mp3"] = str(prev)
        except Exception:
            tmp_mp3.unlink(missing_ok=True)
            raise

    return result


# === 5. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for media_tools including 16-bit and 24-bit WAV RMS scan."""
    from unittest.mock import patch

    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 16-bit synthetic WAV
            w16 = root / "tone16.wav"
            with wave.open(str(w16), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(8000)
                frames = struct.pack("<" + "h" * 4000, *([16000] * 4000))
                wf.writeframes(frames)
            rows16 = scan_wav_rms(w16, 0.0, 0.5, step_sec=0.25)
            assert len(rows16) == 2 and rows16[0]["rms_db"] > -10.0

            # 24-bit synthetic WAV (matches HMS 24-bit PCM output)
            w24 = root / "tone24.wav"
            with wave.open(str(w24), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(3)
                wf.setframerate(8000)
                sample_24 = int(4194304).to_bytes(3, "little", signed=True)
                wf.writeframes(sample_24 * 4000)
            rows24 = scan_wav_rms(w24, 0.0, 0.5, step_sec=0.25)
            assert len(rows24) == 2 and -7.0 < rows24[0]["rms_db"] < -5.0

            # Mocked ffprobe verification
            sample = root / "clip.mp4"
            sample.write_bytes(b"fake")
            payload = json.dumps(
                {
                    "format": {"duration": "10.0"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "width": 1280,
                            "height": 720,
                            "avg_frame_rate": "24/1",
                            "nb_frames": "240",
                        }
                    ],
                }
            )
            fake = subprocess.CompletedProcess(["ffprobe"], 0, payload, "")
            with patch("dveb.media_tools.subprocess.run", return_value=fake):
                meta = probe_media(sample)
                assert meta["width"] == 1280 and meta["frames"] == 240 and meta["fps"] == 24.0

            missing_meta = safe_probe(root / "does_not_exist.mp4")
            assert missing_meta["exists"] is False

        print("[SELFTEST] dveb.media_tools: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.media_tools selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.media_tools: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb media probing & WAV tools")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
