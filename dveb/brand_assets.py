"""BIZMARKE — THE BLACK SIGNAL brand asset discovery, typography helpers, and 10% crimson audit.

Purpose:
    Enforce the 70/20/10 Brand Bible (black/gunmetal foundation, bone-white identity,
    <=10% crimson accent), discover standalone Direction B emblem & watermark PNGs
    under `<pipeline_root>/Brand_Assets/`, escape fonts/text safely for FFmpeg
    `drawtext`, and audit `hook.json` specs for lane compliance.

Inputs / Outputs:
    - Reads `<pipeline_root>/Brand_Assets/` and `hook.json` dicts.
    - Returns asset discovery dicts, resolved PNG paths, escaped filter strings,
      and structured compliance audit reports (`ok`, `level`, `warnings`, `infos`).

Dependencies:
    Python 3.10+ standard library plus `dveb.atomic_io` and `dveb.config`.

CLI Usage:
    python -m dveb.brand_assets --selftest
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from dveb.atomic_io import write_text_atomic
from dveb.config import win_to_colab_path

logger = logging.getLogger(__name__)


# === 1. BRAND CONSTANTS & PALETTE LOCKS ===

BRAND_NAME = "BIZMARKE"
BRAND_UNIVERSE = "THE BLACK SIGNAL"
BRAND_TAGLINE = "ONE VOICE. TWO NIGHTMARES."

# 70/20/10 color architecture: 70% dark foundation, 20% bone-white identity, <=10% crimson accent.
BRAND_PALETTE = {
    "black": "#000000",
    "near_black": "#080808",
    "charcoal": "#1A1A1A",
    "gunmetal": "#25272A",
    "bone_white": "#D6D0C5",
    "blood_crimson": "#BC151D",
    "dark_crimson": "#8C151D",
}

APPROVED_ACCENT_HEXES = {"#BC151D", "#8C151D", "#D6D0C5"}
CRIMSON_HEXES = {"#BC151D", "#8C151D"}

EMBLEM_FILENAME = "bizmarke_direction_b_emblem.png"
WATERMARK_FILENAME = "bizmarke_direction_b_watermark.png"

BRAND_ASSETS_README = """# 337 West / BIZMARKE — THE BLACK SIGNAL Brand Assets

Drop your verified transparent PNG brand files into this folder so DaVinci Effects Builder (dveb)
and Google Colab automatically wire them into OTIO End Stings, Branded 9:16 Shorts, and corner watermarks:

1. bizmarke_direction_b_emblem.png
   - Master transparent PNG of the standalone Direction B Military-Industrial Emblem
     (4 tapered wing bars per side, unbroken vertical spear, broken #BC151D crimson ring).
   - Used for: Resolve OTIO V2 End Stings and the top band of 9:16 BIZMARKE Branded Shorts.

2. bizmarke_direction_b_watermark.png  (optional)
   - Simplified monochrome bone-white (#D6D0C5) transparent silhouette for subtle bottom-right
     corner video watermarks (~18% opacity). Falls back to bizmarke_direction_b_emblem.png if omitted.

Brand Palette Locks (70 / 20 / 10):
- 70% Foundation: #000000 / #080808 / #1A1A1A / #25272A
- 20% Identity:   #D6D0C5 (Bone-White)
- <=10% Accent:   #BC151D (Blood-Crimson, alt #8C151D)
"""


def default_brand_config() -> dict[str, Any]:
    """Return default BIZMARKE brand metadata block for `hook.json`."""
    return {
        "artist_wordmark": BRAND_NAME,
        "universe_subtitle": BRAND_UNIVERSE,
        "tagline": BRAND_TAGLINE,
        "catalog_track_id": "",
        "cover_art_path": "",
        "emblem_path": "",
        "watermark_enabled": True,
        "watermark_opacity": 0.18,
        "watermark_scale_pct": 0.085,
        "end_sting_enabled": True,
        "end_sting_duration_sec": 4.0,
    }


# === 2. BRAND ASSET DISCOVERY & RESOLUTION ===


def ensure_brand_assets_dir(pipeline_root: str | Path, create: bool = True) -> Path:
    """Return `<pipeline_root>/Brand_Assets/` and optionally seed its drop instructions README."""
    brand_dir = Path(pipeline_root).expanduser() / "Brand_Assets"
    if create:
        brand_dir.mkdir(parents=True, exist_ok=True)
        readme = brand_dir / "README.txt"
        if not readme.is_file():
            write_text_atomic(readme, BRAND_ASSETS_README)
            logger.debug("Seeded Brand_Assets drop guide: %s", readme)
    return brand_dir


def discover_brand_assets(pipeline_root: str | Path) -> dict[str, Any]:
    """Scan `<pipeline_root>/Brand_Assets/` for Direction B emblem and watermark PNG assets."""
    brand_dir = Path(pipeline_root).expanduser() / "Brand_Assets"
    png_files: list[Path] = []
    if brand_dir.is_dir():
        # Filter out 0-byte placeholders so broken PNG drops never crash FFmpeg overlay graphs.
        png_files = sorted(
            p for p in brand_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png" and p.stat().st_size > 0
        )

    emblem: Path | None = None
    watermark: Path | None = None

    exact_emblem = brand_dir / EMBLEM_FILENAME
    exact_wm = brand_dir / WATERMARK_FILENAME

    # Emblem priority: exact canonical name -> keyword match -> first valid PNG in folder.
    if exact_emblem.is_file() and exact_emblem.stat().st_size > 0:
        emblem = exact_emblem
    else:
        for p in png_files:
            low = p.name.lower()
            if "emblem" in low or "direction_b" in low or "logo" in low:
                emblem = p
                break
        if emblem is None and png_files:
            emblem = png_files[0]

    # Watermark priority: exact watermark filename -> keyword match -> fall back to emblem PNG.
    if exact_wm.is_file() and exact_wm.stat().st_size > 0:
        watermark = exact_wm
    else:
        for p in png_files:
            if "watermark" in p.name.lower():
                watermark = p
                break
        if watermark is None:
            watermark = emblem

    logger.debug(
        "Brand assets scan (%s): %d PNG(s), emblem=%s, watermark=%s",
        brand_dir,
        len(png_files),
        emblem.name if emblem else "none",
        watermark.name if watermark else "none",
    )
    return {
        "brand_dir": str(brand_dir),
        "colab_brand_dir": win_to_colab_path(brand_dir),
        "expected_emblem_path": str(exact_emblem),
        "expected_watermark_path": str(exact_wm),
        "emblem_png": str(emblem) if emblem else "",
        "watermark_png": str(watermark) if watermark else "",
        "has_emblem": emblem is not None,
        "has_watermark": watermark is not None,
        "files": [p.name for p in png_files],
    }


def resolve_emblem_path(hook_spec: dict[str, Any], pipeline_root: str | Path | None = None) -> Path | None:
    """Resolve the active Direction B emblem PNG (hook override -> Brand_Assets discovery)."""
    brand = hook_spec.get("brand") or {}
    override = str(brand.get("emblem_path") or "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_file() and p.stat().st_size > 0:
            return p
    if pipeline_root is not None:
        assets = discover_brand_assets(pipeline_root)
        if assets["emblem_png"]:
            return Path(assets["emblem_png"])
    # Infer pipeline_root from canonical layout: <pipeline_root>/Hooks/<slug>.
    hook_dir = (hook_spec.get("paths") or {}).get("hook_dir")
    if hook_dir:
        inferred = Path(hook_dir).parent.parent
        assets = discover_brand_assets(inferred)
        if assets["emblem_png"]:
            return Path(assets["emblem_png"])
    return None


def resolve_watermark_path(hook_spec: dict[str, Any], pipeline_root: str | Path | None = None) -> Path | None:
    """Resolve the Direction B watermark PNG (Brand_Assets watermark -> emblem fallback)."""
    inferred_root = pipeline_root
    if inferred_root is None:
        hook_dir = (hook_spec.get("paths") or {}).get("hook_dir")
        if hook_dir:
            inferred_root = Path(hook_dir).parent.parent
    if inferred_root is not None:
        assets = discover_brand_assets(inferred_root)
        if assets["watermark_png"]:
            return Path(assets["watermark_png"])
    return resolve_emblem_path(hook_spec, pipeline_root=inferred_root)


# === 3. FFMPEG TYPOGRAPHY ESCAPING ===


def find_industrial_font_path() -> Path | None:
    """Locate a built-in condensed/industrial sans-serif TTF font on Windows or Linux for FFmpeg drawtext."""
    candidates: list[Path] = []
    # Check Windows system fonts first (Bahnschrift matches the sharp industrial brand look).
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    win_fonts = Path(windir) / "Fonts"
    if win_fonts.is_dir():
        for name in ("bahnschrift.ttf", "segoeuib.ttf", "arialbd.ttf", "impact.ttf", "arial.ttf"):
            candidates.append(win_fonts / name)
    # Linux fallback paths keep Google Colab GPU renders visually consistent.
    for linux_font in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSansNarrow-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        candidates.append(Path(linux_font))
    for path in candidates:
        if path.is_file():
            logger.debug("Selected industrial drawtext font: %s", path)
            return path
    logger.warning("No industrial TTF font found; FFmpeg drawtext will rely on Fontconfig default.")
    return None


def ffmpeg_escape_font_path(font_path: Path) -> str:
    """Escape a Windows or POSIX font path for FFmpeg `drawtext=fontfile='...'`."""
    # FFmpeg filtergraph syntax treats ':' as an option separator, so Windows "C:/..."
    # drive letters must be escaped as "C\:/..." inside fontfile='...'.
    posix = str(font_path).replace("\\", "/")
    return posix.replace(":", "\\:")


def ffmpeg_escape_drawtext(text: str) -> str:
    """Escape text cleanly for FFmpeg `drawtext=text='...'`."""
    # Escape backslashes first, then FFmpeg option/expansion characters (: ' %).
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


# === 4. 10% CRIMSON COMPLIANCE AUDIT ===


def audit_brand_compliance(
    hook_spec: dict[str, Any],
    pipeline_root: str | Path | None = None,
) -> dict[str, Any]:
    """Audit a `hook.json` spec against the BIZMARKE — THE BLACK SIGNAL Brand Bible."""
    lane = str(hook_spec.get("brand_lane") or "PAINLESS").upper()
    shots = hook_spec.get("shots") or []
    tc = hook_spec.get("title_card") or {}
    brand = {**default_brand_config(), **(hook_spec.get("brand") or {})}

    warnings: list[str] = []
    infos: list[str] = []

    crimson_heavy_shots = 0
    crimson_flash_shots = 0
    crimson_flare_shots = 0

    for shot in shots:
        stack = shot.get("fx_stack") or {}
        snare = stack.get("snare_flash") or {}
        ana = stack.get("anamorphic_flare") or {}
        hal = stack.get("halation") or {}

        has_crimson_flash = bool(snare.get("enabled")) and str(snare.get("color_hex", "")).upper() in CRIMSON_HEXES
        has_crimson_flare = bool(ana.get("enabled")) and str(ana.get("tint", "")).lower() == "crimson"
        has_strong_red_hal = (
            bool(hal.get("enabled"))
            and float(hal.get("gain", 0.0)) >= 0.32
            and float(hal.get("red_scale", 0.0)) >= 1.5
        )
        if has_crimson_flash:
            crimson_flash_shots += 1
        if has_crimson_flare:
            crimson_flare_shots += 1
        # Strong red halation counts as crimson-heavy only in PUBLIC_EXECUTION, which should stay cold blue-black.
        if has_crimson_flash or has_crimson_flare or (has_strong_red_hal and lane == "PUBLIC_EXECUTION"):
            crimson_heavy_shots += 1

    total_shots = max(1, len(shots))
    crimson_ratio = round(crimson_heavy_shots / total_shots, 3)

    # Enforce lane-specific 10% Crimson Accent rules so hooks never look red-washed.
    if lane == "PUBLIC_EXECUTION":
        if crimson_flash_shots > 0 or crimson_flare_shots > 0:
            warnings.append(
                f"PUBLIC EXECUTION 10% Crimson Rule: {crimson_flash_shots} crimson snare flash(es) and "
                f"{crimson_flare_shots} crimson anamorphic flare(s) active. Keep PUBLIC EXECUTION cold blue-black "
                "with bone-white (#D6D0C5) or cyan accents and minimal crimson."
            )
    elif lane == "PAINLESS":
        if crimson_flash_shots > 0 and crimson_flare_shots > 0 and crimson_ratio > 0.5:
            warnings.append(
                f"PAINLESS 10% Crimson Rule: {int(crimson_ratio * 100)}% of shots stack crimson flashes & flares. "
                "Keep crimson accents selective (climaxes/bridges) so footage stays dark 70/20/10 instead of red-washed."
            )

    # Title card palette lock check against #BC151D, #8C151D, or #D6D0C5.
    if tc.get("enabled"):
        accent = str(tc.get("accent_hex") or "#BC151D").upper()
        if accent not in APPROVED_ACCENT_HEXES:
            warnings.append(
                f"Title accent color {accent} is outside BIZMARKE Brand Bible locks (#BC151D, #8C151D, #D6D0C5)."
            )

    # Direction B emblem availability check (non-blocking info when absent).
    emblem = resolve_emblem_path(hook_spec, pipeline_root=pipeline_root)
    if emblem is None:
        infos.append(
            f"Direction B emblem PNG not yet placed in Brand_Assets/{EMBLEM_FILENAME} "
            "(End Stings & Branded 9:16 will use clean typographic lockup until dropped in)."
        )
    else:
        infos.append(f"Direction B emblem active: {emblem.name}")

    # 337 West Catalog / release provenance metadata check.
    if not str(brand.get("catalog_track_id") or "").strip():
        infos.append("Optional: link a 337 West Catalog / Suno Track ID for release provenance tracking.")
    cover = str(brand.get("cover_art_path") or "").strip()
    if cover and not Path(cover).expanduser().is_file():
        warnings.append(f"Linked cover art path does not exist: {cover}")

    logger.debug(
        "Brand audit lane=%s crimson_ratio=%.3f warnings=%d emblem_active=%s",
        lane,
        crimson_ratio,
        len(warnings),
        emblem is not None,
    )
    return {
        "ok": len(warnings) == 0,
        "level": "pass" if len(warnings) == 0 else "warn",
        "brand_lane": lane,
        "crimson_ratio": crimson_ratio,
        "emblem_active": emblem is not None,
        "emblem_path": str(emblem) if emblem else "",
        "warnings": warnings,
        "infos": infos,
    }


# === 5. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for brand asset discovery, font lookup, and 10% crimson audit."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = ensure_brand_assets_dir(root, create=True)
            assert (bdir / "README.txt").is_file()

            empty_assets = discover_brand_assets(root)
            assert empty_assets["has_emblem"] is False

            # Drop a fake emblem PNG
            emblem_file = bdir / EMBLEM_FILENAME
            emblem_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            found = discover_brand_assets(root)
            assert found["has_emblem"] is True and found["watermark_png"] == str(emblem_file)

            # Audit PUBLIC_EXECUTION violation vs clean PASS
            bad_spec = {
                "brand_lane": "PUBLIC_EXECUTION",
                "title_card": {"enabled": True, "accent_hex": "#00FF00"},
                "shots": [
                    {
                        "fx_stack": {
                            "snare_flash": {"enabled": True, "color_hex": "#BC151D"},
                            "anamorphic_flare": {"enabled": True, "tint": "crimson"},
                        }
                    }
                ],
            }
            audit_bad = audit_brand_compliance(bad_spec, pipeline_root=root)
            assert audit_bad["ok"] is False and len(audit_bad["warnings"]) == 2

            good_spec = {
                "brand_lane": "PAINLESS",
                "title_card": {"enabled": True, "accent_hex": "#BC151D"},
                "brand": {"catalog_track_id": "337W-001"},
                "shots": [
                    {
                        "fx_stack": {
                            "snare_flash": {"enabled": True, "color_hex": "#D6D0C5"},
                            "halation": {"enabled": True, "gain": 0.26, "red_scale": 1.65},
                        }
                    }
                ],
            }
            audit_good = audit_brand_compliance(good_spec, pipeline_root=root)
            assert audit_good["ok"] is True and audit_good["emblem_active"] is True

        print("[SELFTEST] dveb.brand_assets: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.brand_assets selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.brand_assets: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb BIZMARKE brand assets and compliance audit")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
