"""Brand lane FX presets and Resolve Free Fusion module catalog for `dveb`.

Purpose:
    Define the single source of truth for all 13 Free-tier Fusion FX modules,
    anamorphic lens tint RGB ratios, and the 4 BIZMARKE/337 West brand-lane presets
    (`PAINLESS`, `PUBLIC_EXECUTION`, `DOC_BTM`, `CLEAN_DAYLIGHT`).

Inputs / Outputs:
    - Takes optional case-insensitive preset names or aliases.
    - Returns deep-copied module stacks and UI metadata dicts so edits never mutate globals.

Dependencies:
    Python 3.10+ standard library only (`copy`, `logging`).

CLI Usage:
    python -m dveb.fx_presets --selftest
"""

from __future__ import annotations

import copy
import logging
from typing import Any

logger = logging.getLogger(__name__)


# === 1. FREE-TIER MODULE CATALOG ===

# Guaranteed Free-tier Fusion module catalog (drives both fx_compiler and Web Studio UI).
# Keep SoftGlow gains <= 0.38 everywhere here so additive highlights never clip on 720p footage.
FX_MODULE_CATALOG: dict[str, dict[str, Any]] = {
    "film_grade": {
        "label": "Film Grade (Contrast / Lift / Sat)",
        "category": "Color & Look",
        "description": "Base BrightnessContrast grade clamped for 720p/1080p highlight safety.",
        "defaults": {
            "enabled": True,
            "gain": 1.0,
            "lift": -0.006,
            "contrast": 0.06,
            "saturation": 1.05,
        },
    },
    "halation": {
        "label": "35mm Halation Glow",
        "category": "Color & Look",
        "description": "Warm red/amber SoftGlow highlight halation (Gain safely clamped <= 0.38).",
        "defaults": {
            "enabled": False,
            "threshold": 0.78,
            "gain": 0.28,
            "glow_size": 15.0,
            "red_scale": 1.65,
            "green_scale": 0.45,
            "blue_scale": 0.06,
        },
    },
    "anamorphic_flare": {
        "label": "Anamorphic Horizontal Flare",
        "category": "Optical",
        "description": "Native LockXY=0 SoftGlow streak (Cyan, Crimson, Amber, or Bone tint).",
        "defaults": {
            "enabled": False,
            "tint": "cyan",
            "threshold": 0.82,
            "gain": 0.28,
            "x_glow_size": 68.0,
            "y_glow_size": 2.0,
        },
    },
    "volumetric_rays": {
        "label": "Volumetric Light / Dust Rays",
        "category": "Optical",
        "description": "Luma-keyed radial DirectionalBlur screened softly back over highlights.",
        "defaults": {
            "enabled": False,
            "key_lift": -0.70,
            "key_gain": 2.0,
            "blur_length": 0.12,
            "blend": 0.22,
        },
    },
    "beat_shake": {
        "label": "Beat Impact Shake & Punch-Zoom",
        "category": "Motion & Hits",
        "description": "Mirror-edged (Edges=3) Transform driven by selected HMS beat hit frames.",
        "defaults": {
            "enabled": False,
            "ambient_drift": False,
            "shake_amp": 0.013,
            "angle_amp": 1.2,
            "zoom_punch": 0.038,
            "decay": 0.35,
            "base_zoom": 1.0,
            "blend": 0.90,
        },
    },
    "snare_flash": {
        "label": "2-Frame Snare Flash",
        "category": "Motion & Hits",
        "description": "Hard 2-frame Bone-White (#D6D0C5) or Crimson (#BC151D) hit flash on beats.",
        "defaults": {
            "enabled": False,
            "color_hex": "#D6D0C5",
            "flash_frames": 2,
            "blend": 1.0,
        },
    },
    "strobe_flash": {
        "label": "Exponential Strobe / Cryo Flash",
        "category": "Motion & Hits",
        "description": "Smooth exponential BrightnessContrast exposure spike on hit frames.",
        "defaults": {
            "enabled": False,
            "intensity": 0.30,
            "decay": 0.50,
            "blend": 0.75,
        },
    },
    "impact_blur": {
        "label": "Radial Impact Shockwave Blur",
        "category": "Motion & Hits",
        "description": "Zoom DirectionalBlur burst synced to hit frames.",
        "defaults": {
            "enabled": False,
            "length": 0.05,
            "decay": 0.42,
            "blend": 0.65,
        },
    },
    "whip_zoom": {
        "label": "End-of-Clip Whip-Zoom Surge",
        "category": "Transitions",
        "description": "Accelerating zoom + radial blur across the final frames of the shot.",
        "defaults": {
            "enabled": False,
            "ramp_frames": 14,
            "zoom_amount": 0.16,
            "blur_amount": 0.08,
            "blend": 0.90,
        },
    },
    "film_burn": {
        "label": "End-of-Clip Film Burn / Light Leak",
        "category": "Transitions",
        "description": "Warm amber highlight bloom + daylight flash transition on final frames.",
        "defaults": {
            "enabled": False,
            "lead_frames": 22,
            "burn_gain": 0.90,
            "daylight_flash_gain": 0.50,
            "blend": 0.88,
        },
    },
    "chromatic_aberration": {
        "label": "Chromatic Aberration (ChannelBoolean)",
        "category": "Optical",
        "description": "Subtle red-channel edge split (singular ChannelBoolean), optionally pulsing on beats.",
        "defaults": {
            "enabled": True,
            "shift_size": 1.0032,
            "pulse_on_hits": True,
            "pulse_amount": 0.0055,
            "blend": 0.72,
        },
    },
    "vignette": {
        "label": "Cinematic Soft Vignette",
        "category": "Color & Look",
        "description": "Inverted soft EllipseMask darkening frame edges cleanly.",
        "defaults": {
            "enabled": False,
            "soft_edge": 0.28,
            "width": 1.05,
            "height": 1.05,
            "darkness_gain": 0.55,
            "blend": 0.65,
        },
    },
    "film_grain": {
        "label": "35mm 400T Film Grain",
        "category": "Texture",
        "description": "Native FilmGrain overlay adding crisp 35mm organic texture.",
        "defaults": {
            "enabled": True,
            "strength": 0.026,
            "size": 1.18,
            "roughness": 0.55,
            "blend": 0.38,
        },
    },
}

# RGB ColorScale multipliers applied to SoftGlow inside Anamorphic Horizontal Flare.
ANAMORPHIC_TINTS: dict[str, tuple[float, float, float]] = {
    "cyan": (0.12, 0.85, 1.50),
    "crimson": (1.65, 0.22, 0.18),
    "amber": (1.55, 0.88, 0.25),
    "bone": (1.15, 1.12, 1.06),
}


# === 2. BRAND LANE PRESETS ===


def _make_stack(**overrides: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Create a complete module stack from catalog defaults merged with overrides."""
    # Deep-copy catalog defaults so mutating one preset/shot stack never leaks into another.
    stack: dict[str, dict[str, Any]] = {
        key: copy.deepcopy(meta["defaults"]) for key, meta in FX_MODULE_CATALOG.items()
    }
    for mod_key, mod_vals in overrides.items():
        if mod_key in stack:
            stack[mod_key].update(mod_vals)
    return stack


BRAND_PRESETS: dict[str, dict[str, Any]] = {
    "PAINLESS": {
        "label": "PAINLESS (Industrial Crimson / Hard Hits)",
        "description": "BIZMARKE PAINLESS lane: iron contrast, subtle halation, snare door-rattle shakes, bone-white 2-frame flashes, pulsing CA, and 35mm 400T grain.",
        "marker_color": "RED",
        "stack": _make_stack(
            film_grade={"enabled": True, "gain": 1.0, "lift": -0.008, "contrast": 0.08, "saturation": 1.04},
            halation={"enabled": True, "threshold": 0.78, "gain": 0.26, "glow_size": 14.0, "red_scale": 1.65, "green_scale": 0.32, "blue_scale": 0.10},
            beat_shake={"enabled": True, "ambient_drift": False, "shake_amp": 0.013, "angle_amp": 1.2, "zoom_punch": 0.036, "decay": 0.38, "base_zoom": 1.0, "blend": 0.90},
            snare_flash={"enabled": True, "color_hex": "#D6D0C5", "flash_frames": 2, "blend": 1.0},
            chromatic_aberration={"enabled": True, "shift_size": 1.0032, "pulse_on_hits": True, "pulse_amount": 0.006, "blend": 0.72},
            vignette={"enabled": True, "soft_edge": 0.28, "width": 1.06, "height": 1.06, "darkness_gain": 0.62, "blend": 0.55},
            film_grain={"enabled": True, "strength": 0.026, "size": 1.15, "roughness": 0.55, "blend": 0.38},
        ),
    },
    "PUBLIC_EXECUTION": {
        "label": "PUBLIC EXECUTION (Cold Blue-Black / Cyan Anamorphic)",
        "description": "BIZMARKE PUBLIC EXECUTION lane: cold shadow lift, cyan anamorphic lens streak, atmospheric volumetric dust rays, subtle handheld drift, CA, and 400T grain.",
        "marker_color": "CYAN",
        "stack": _make_stack(
            film_grade={"enabled": True, "gain": 1.0, "lift": -0.006, "contrast": 0.06, "saturation": 0.96},
            halation={"enabled": True, "threshold": 0.80, "gain": 0.22, "glow_size": 14.0, "red_scale": 1.35, "green_scale": 0.55, "blue_scale": 0.25},
            anamorphic_flare={"enabled": True, "tint": "cyan", "threshold": 0.82, "gain": 0.28, "x_glow_size": 72.0, "y_glow_size": 2.0},
            volumetric_rays={"enabled": True, "key_lift": -0.72, "key_gain": 2.0, "blur_length": 0.12, "blend": 0.20},
            beat_shake={"enabled": True, "ambient_drift": True, "shake_amp": 0.009, "angle_amp": 0.7, "zoom_punch": 0.025, "decay": 0.35, "base_zoom": 1.01, "blend": 0.80},
            chromatic_aberration={"enabled": True, "shift_size": 1.0032, "pulse_on_hits": False, "pulse_amount": 0.0, "blend": 0.68},
            vignette={"enabled": True, "soft_edge": 0.30, "width": 1.05, "height": 1.05, "darkness_gain": 0.56, "blend": 0.60},
            film_grain={"enabled": True, "strength": 0.028, "size": 1.20, "roughness": 0.55, "blend": 0.40},
        ),
    },
    "DOC_BTM": {
        "label": "DOC / LIVE ARENA (Behind the Music)",
        "description": "Documentary & live-arena trailer look: punchy grade, amber/red stage glow, exponential cryo/pyro flashes, shockwave blur, and handheld energy.",
        "marker_color": "BLUE",
        "stack": _make_stack(
            film_grade={"enabled": True, "gain": 1.02, "lift": -0.006, "contrast": 0.07, "saturation": 1.06},
            halation={"enabled": True, "threshold": 0.76, "gain": 0.30, "glow_size": 13.0, "red_scale": 1.45, "green_scale": 0.65, "blue_scale": 0.20},
            strobe_flash={"enabled": True, "intensity": 0.28, "decay": 0.50, "blend": 0.75},
            beat_shake={"enabled": True, "ambient_drift": True, "shake_amp": 0.011, "angle_amp": 0.9, "zoom_punch": 0.045, "decay": 0.42, "base_zoom": 1.02, "blend": 0.90},
            impact_blur={"enabled": True, "length": 0.045, "decay": 0.45, "blend": 0.60},
            vignette={"enabled": True, "soft_edge": 0.28, "width": 1.08, "height": 1.08, "darkness_gain": 0.58, "blend": 0.50},
            chromatic_aberration={"enabled": False, "shift_size": 1.0025, "pulse_on_hits": False, "pulse_amount": 0.0, "blend": 0.50},
            film_grain={"enabled": True, "strength": 0.020, "size": 1.10, "roughness": 0.50, "blend": 0.30},
        ),
    },
    "CLEAN_DAYLIGHT": {
        "label": "CLEAN DAYLIGHT / ESCAPE",
        "description": "Crisp high-clarity daylight look with light 35mm 400T grain and subtle CA.",
        "marker_color": "GREEN",
        "stack": _make_stack(
            film_grade={"enabled": True, "gain": 1.01, "lift": 0.0, "contrast": 0.04, "saturation": 1.03},
            chromatic_aberration={"enabled": True, "shift_size": 1.0025, "pulse_on_hits": False, "pulse_amount": 0.0, "blend": 0.55},
            film_grain={"enabled": True, "strength": 0.020, "size": 1.15, "roughness": 0.52, "blend": 0.30},
        ),
    },
}


# === 3. PRESET LOOKUP & METADATA ===


def normalize_preset_name(name: str | None) -> str:
    """Resolve a case-insensitive preset name to a valid key in BRAND_PRESETS."""
    if not name:
        return "PAINLESS"
    key = name.strip().upper().replace("-", "_").replace(" ", "_")
    if key in BRAND_PRESETS:
        return key
    # Support short CLI/UI aliases and default unknown strings safely to PAINLESS.
    aliases = {
        "PUBLIC": "PUBLIC_EXECUTION",
        "EXECUTION": "PUBLIC_EXECUTION",
        "DOC": "DOC_BTM",
        "BTM": "DOC_BTM",
        "DAYLIGHT": "CLEAN_DAYLIGHT",
        "CLEAN": "CLEAN_DAYLIGHT",
    }
    resolved = aliases.get(key, "PAINLESS")
    if key not in aliases:
        logger.debug("Unknown preset %r; falling back to %s", name, resolved)
    return resolved


def get_preset_stack(preset_name: str) -> dict[str, dict[str, Any]]:
    """Return a fresh deep copy of the FX module stack for the requested preset."""
    key = normalize_preset_name(preset_name)
    # Deep copy guarantees callers (Web Studio edits, hook overrides) never mutate global defaults.
    return copy.deepcopy(BRAND_PRESETS[key]["stack"])


def get_preset_marker_color(preset_name: str) -> str:
    """Return the Resolve marker color associated with a preset."""
    key = normalize_preset_name(preset_name)
    return str(BRAND_PRESETS[key].get("marker_color", "CYAN"))


def list_presets_metadata() -> dict[str, Any]:
    """Return catalog + presets payload suitable for CLI display and Web Studio UI."""
    return {
        "catalog": copy.deepcopy(FX_MODULE_CATALOG),
        "tints": list(ANAMORPHIC_TINTS.keys()),
        "presets": {
            key: {
                "key": key,
                "label": val["label"],
                "description": val["description"],
                "marker_color": val["marker_color"],
                "stack": copy.deepcopy(val["stack"]),
            }
            for key, val in BRAND_PRESETS.items()
        },
    }


# === 4. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for FX presets and module catalog."""
    try:
        assert normalize_preset_name("painless") == "PAINLESS"
        assert normalize_preset_name("public") == "PUBLIC_EXECUTION"
        assert normalize_preset_name("btm") == "DOC_BTM"
        for key in BRAND_PRESETS:
            stack = get_preset_stack(key)
            assert set(stack.keys()) == set(FX_MODULE_CATALOG.keys())
            # Guardrail: no preset exceeds SoftGlow safe Gain 0.38
            assert float(stack["halation"]["gain"]) <= 0.38
            assert float(stack["anamorphic_flare"]["gain"]) <= 0.38
        meta = list_presets_metadata()
        assert len(meta["presets"]) == 4 and "film_grain" in meta["catalog"]
        print("[SELFTEST] dveb.fx_presets: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.fx_presets selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.fx_presets: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb FX preset definitions")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
