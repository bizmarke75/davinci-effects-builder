"""Modular Native DaVinci Resolve Free (21.x+) Fusion `.setting` Lua compiler.

Purpose:
    Compile declarative JSON FX stacks and title specs into validated Resolve Free
    `MacroOperator` `.setting` Lua files with zero Studio ResolveFX dependencies.
    Enforces hard safety guardrails: clamped additive `SoftGlow` gain (`<= 0.38`),
    `Edges = 3` (Mirror) on every `Transform`, singular `ChannelBoolean`, `Tools = ordered()`,
    frame-0 safe title opacity, and bundled `Open Sans` font styles.

Inputs / Outputs:
    - Takes FX stack dicts, hit frame lists, title card settings, or `hook.json` dicts.
    - Outputs validated Fusion `.setting` Lua strings or `{posix_archive_path: lua_text}` maps.

Dependencies:
    Python 3.10+ standard library plus `dveb.config` and `dveb.fx_presets`.

CLI Usage:
    python -m dveb.fx_compiler --selftest
"""

from __future__ import annotations

import logging
import re
from typing import Any

from dveb.config import sanitize_lua_identifier, sanitize_slug
from dveb.fx_presets import ANAMORPHIC_TINTS, FX_MODULE_CATALOG, get_preset_stack

logger = logging.getLogger(__name__)


# === 1. FREE-TIER GUARDRAILS & CONSTANTS ===

# Hard Free-tier guardrails (prevent blown-out highlights and Studio watermark triggers).
MAX_SAFE_SOFTGLOW_GAIN = 0.38
MIN_EFFECT_SOFTGLOW_THRESHOLD = 0.65
MIN_TITLE_SOFTGLOW_THRESHOLD = 0.40
MAX_SAFE_CONTRAST = 0.14
ALLOWED_TITLE_STYLES = {"Regular", "Bold"}

# Substrings that crash Fusion Free or trigger Resolve Studio-only watermarks.
BANNED_STUDIO_PATTERNS = (
    "ChannelBooleans",  # Plural class name crashes Fusion (must be singular ChannelBoolean)
    "SubTree",  # MacroOperator requires Tools = ordered()
    "FilmLookCreator",
    "ResolveFX",
    "MagicMask",
    "Deflicker",
    "HalationOFX",
)


# === 2. LUA FORMATTING & EXPRESSION HELPERS ===


def clamp(val: float, lo: float, hi: float) -> float:
    """Clamp a numeric value strictly into `[lo, hi]`."""
    return max(lo, min(hi, float(val)))


def hex_to_rgb01(hex_color: str) -> tuple[float, float, float]:
    """Convert `#RRGGBB` to normalized 0..1 RGB tuple (defaults to bone-white #D6D0C5)."""
    cleaned = (hex_color or "").strip().lstrip("#")
    if len(cleaned) != 6 or not re.fullmatch(r"[0-9A-Fa-f]{6}", cleaned):
        logger.debug("Invalid hex color %r; defaulting to bone-white #D6D0C5", hex_color)
        return (0.839, 0.816, 0.773)
    r = int(cleaned[0:2], 16) / 255.0
    g = int(cleaned[2:4], 16) / 255.0
    b = int(cleaned[4:6], 16) / 255.0
    return (round(r, 3), round(g, 3), round(b, 3))


def lua_escape(text: str) -> str:
    """Escape a Python string for safe embedding inside double-quoted Lua literals."""
    return str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n")


def _fmt_num(val: float | int) -> str:
    """Format int/float cleanly for Lua literals without trailing zeros or `-0`."""
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, int):
        return str(val)
    formatted = f"{float(val):.4f}".rstrip("0").rstrip(".")
    return formatted if formatted and formatted != "-0" else "0"


def _exp_pulse_sum(hit_frames: list[int], decay: float) -> str:
    """Build a Fusion Lua expression summing exponential decay pulses at hit frames."""
    clean = sorted({max(0, int(f)) for f in hit_frames})
    if not clean:
        return "0"
    # Each term peaks at 1.0 when time == f and decays symmetrically via exp(-|time - f| * decay).
    d = _fmt_num(clamp(decay, 0.08, 2.0))
    terms = [f"exp(-abs(time-{f})*{d})" for f in clean]
    return "(" + " + ".join(terms) + ")" if len(terms) > 1 else terms[0]


def _flash_window_condition(hit_frames: list[int], flash_frames: int) -> str:
    """Build a Fusion Lua `iif` boolean condition covering N frames starting at each hit."""
    clean = sorted({max(0, int(f)) for f in hit_frames})
    span = max(1, min(6, int(flash_frames)))
    if not clean:
        return "false"
    # Inclusive frame range [f, f + span - 1] yields an exact N-frame hard flash per hit.
    parts = [f"(time>={f} and time<={f + span - 1})" for f in clean]
    return " or ".join(parts)


def _render_input_block(key: str, spec: Any, indent: str = "\t\t\t\t\t\t") -> list[str]:
    """Render a single Fusion `Inputs` entry into indented Lua lines."""
    if isinstance(spec, dict) and "_link" in spec:
        op, src = spec["_link"]
        return [
            f"{indent}{key} = Input {{",
            f'{indent}\tSourceOp = "{op}",',
            f'{indent}\tSource = "{src}",',
            f"{indent}}},",
        ]
    if isinstance(spec, dict) and "_expr" in spec:
        val = spec["value"]
        expr = lua_escape(spec["_expr"])
        if isinstance(val, tuple):
            val_str = "{ " + ", ".join(_fmt_num(v) for v in val) + " }"
        else:
            val_str = _fmt_num(val)
        return [
            f"{indent}{key} = Input {{",
            f"{indent}\tValue = {val_str},",
            f'{indent}\tExpression = "{expr}",',
            f"{indent}}},",
        ]
    if isinstance(spec, dict) and "_fuid" in spec:
        return [f'{indent}{key} = Input {{ Value = FuID {{ "{lua_escape(spec["_fuid"])}" }}, }},']
    if isinstance(spec, tuple):
        val_str = "{ " + ", ".join(_fmt_num(v) for v in spec) + " }"
        return [f"{indent}{key} = Input {{ Value = {val_str}, }},"]
    if isinstance(spec, str):
        return [f'{indent}{key} = Input {{ Value = "{lua_escape(spec)}", }},']
    return [f"{indent}{key} = Input {{ Value = {_fmt_num(spec)}, }},"]


def _render_tool(
    op_name: str,
    op_type: str,
    inputs: dict[str, Any],
    pos: tuple[float, float],
    ctrl_w_zoom: bool = False,
) -> list[str]:
    lines = [f"\t\t\t\t{op_name} = {op_type} {{"]
    if ctrl_w_zoom:
        lines.append("\t\t\t\t\tCtrlWZoom = false,")
    lines.append("\t\t\t\t\tInputs = {")
    for k, v in inputs.items():
        lines.extend(_render_input_block(k, v))
    lines.append("\t\t\t\t\t},")
    lines.append(f"\t\t\t\t\tViewInfo = OperatorInfo {{ Pos = {{ {_fmt_num(pos[0])}, {_fmt_num(pos[1])} }} }},")
    lines.append("\t\t\t\t},")
    return lines


def _render_macro(
    macro_name: str,
    instance_inputs: list[dict[str, Any]],
    output_op: str,
    tools_lines: list[str],
    main_input_op: str | None = None,
) -> str:
    safe_name = sanitize_lua_identifier(macro_name, prefix="FX_")
    lines = [
        "{",
        "\tTools = ordered() {",
        f"\t\t{safe_name} = MacroOperator {{",
        "\t\t\tInputs = ordered() {",
    ]
    if main_input_op is not None:
        lines.extend(
            [
                "\t\t\t\tMainInput1 = InstanceInput {",
                f'\t\t\t\t\tSourceOp = "{main_input_op}",',
                '\t\t\t\t\tSource = "Input",',
                "\t\t\t\t},",
            ]
        )
    for idx, inp in enumerate(instance_inputs, start=1):
        lines.append(f"\t\t\t\tInput{idx} = InstanceInput {{")
        lines.append(f'\t\t\t\t\tSourceOp = "{inp["op"]}",')
        lines.append(f'\t\t\t\t\tSource = "{inp["source"]}",')
        lines.append(f'\t\t\t\t\tName = "{lua_escape(inp["name"])}",')
        if "default" in inp and inp["default"] is not None:
            lines.append(f'\t\t\t\t\tDefault = {_fmt_num(inp["default"])},')
        lines.append("\t\t\t\t},")
    lines.extend(
        [
            "\t\t\t},",
            "\t\t\tOutputs = {",
            "\t\t\t\tMainOutput1 = InstanceOutput {",
            f'\t\t\t\t\tSourceOp = "{output_op}",',
            '\t\t\t\t\tSource = "Output",',
            "\t\t\t\t}",
            "\t\t\t},",
            "\t\t\tViewInfo = GroupInfo { Pos = { 0, 0 } },",
            "\t\t\tTools = ordered() {",
        ]
    )
    lines.extend(tools_lines)
    lines.extend(
        [
            "\t\t\t},",
            "\t\t}",
            "\t},",
            f'\tActiveTool = "{safe_name}"',
            "}",
            "",
        ]
    )
    return "\n".join(lines)


# === 3. EFFECT MACRO COMPILER ===


def _merge_stack_defaults(fx_stack: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Fill missing module keys with catalog defaults so partial JSON stacks compile safely."""
    merged: dict[str, dict[str, Any]] = {}
    src = fx_stack or {}
    for mod_key, meta in FX_MODULE_CATALOG.items():
        cfg = dict(meta["defaults"])
        if isinstance(src.get(mod_key), dict):
            cfg.update(src[mod_key])
        merged[mod_key] = cfg
    return merged


def compile_effect_macro(
    macro_name: str,
    fx_stack: dict[str, Any],
    hit_frames: list[int] | None = None,
    total_frames: int = 240,
) -> str:
    """Compile a declarative JSON FX stack into a verified Resolve Free Edit Effect `.setting`."""
    stack = _merge_stack_defaults(fx_stack)
    hits = sorted({max(0, min(max(1, total_frames) - 1, int(f))) for f in (hit_frames or [])})
    total_f = max(24, int(total_frames))

    tools: list[str] = []
    controls: list[dict[str, Any]] = []
    x_pos = -440.0
    step_x = 115.0

    # Always begin with FilmGrade as stable MainInput1 anchor so input wiring never breaks
    # even when optional modules are toggled off.
    fg = stack["film_grade"]
    fg_enabled = bool(fg.get("enabled", True))
    fg_gain = clamp(fg.get("gain", 1.0), 0.5, 1.4) if fg_enabled else 1.0
    fg_lift = clamp(fg.get("lift", -0.006), -0.08, 0.08) if fg_enabled else 0.0
    fg_contrast = clamp(fg.get("contrast", 0.06), -0.15, MAX_SAFE_CONTRAST) if fg_enabled else 0.0
    fg_sat = clamp(fg.get("saturation", 1.05), 0.0, 1.5) if fg_enabled else 1.0

    tools.extend(
        _render_tool(
            "FilmGrade",
            "BrightnessContrast",
            {
                "Gain": fg_gain,
                "Lift": fg_lift,
                "Contrast": fg_contrast,
                "Saturation": fg_sat,
            },
            (x_pos, 16.5),
            ctrl_w_zoom=True,
        )
    )
    if fg_enabled:
        controls.append({"op": "FilmGrade", "source": "Contrast", "name": "Grade Contrast", "default": fg_contrast})
        controls.append({"op": "FilmGrade", "source": "Saturation", "name": "Grade Saturation", "default": fg_sat})
    prev_op = "FilmGrade"
    x_pos += step_x

    # 2. Halation (Red/Amber SoftGlow — strictly clamped Gain <= 0.38)
    hal = stack["halation"]
    if hal.get("enabled"):
        h_gain = clamp(hal.get("gain", 0.28), 0.0, MAX_SAFE_SOFTGLOW_GAIN)
        h_thresh = clamp(hal.get("threshold", 0.78), MIN_EFFECT_SOFTGLOW_THRESHOLD, 0.98)
        h_size = clamp(hal.get("glow_size", 15.0), 2.0, 60.0)
        tools.extend(
            _render_tool(
                "HalationGlow",
                "SoftGlow",
                {
                    "Threshold": h_thresh,
                    "Gain": h_gain,
                    "XGlowSize": h_size,
                    "ColorScale": 1,
                    "RedScale": clamp(hal.get("red_scale", 1.65), 0.0, 2.0),
                    "GreenScale": clamp(hal.get("green_scale", 0.45), 0.0, 2.0),
                    "BlueScale": clamp(hal.get("blue_scale", 0.06), 0.0, 2.0),
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append({"op": "HalationGlow", "source": "Gain", "name": "Halation Glow", "default": h_gain})
        prev_op = "HalationGlow"
        x_pos += step_x

    # 3. Anamorphic Horizontal Flare (LockXY=0 SoftGlow)
    ana = stack["anamorphic_flare"]
    if ana.get("enabled"):
        a_gain = clamp(ana.get("gain", 0.28), 0.0, MAX_SAFE_SOFTGLOW_GAIN)
        a_thresh = clamp(ana.get("threshold", 0.82), MIN_EFFECT_SOFTGLOW_THRESHOLD, 0.98)
        a_x = clamp(ana.get("x_glow_size", 68.0), 15.0, 120.0)
        a_y = clamp(ana.get("y_glow_size", 2.0), 1.0, 8.0)
        tint_key = str(ana.get("tint", "cyan")).lower()
        r_s, g_s, b_s = ANAMORPHIC_TINTS.get(tint_key, ANAMORPHIC_TINTS["cyan"])
        tools.extend(
            _render_tool(
                "AnamorphicFlare",
                "SoftGlow",
                {
                    "LockXY": 0,
                    "Threshold": a_thresh,
                    "Gain": a_gain,
                    "XGlowSize": a_x,
                    "YGlowSize": a_y,
                    "ColorScale": 1,
                    "RedScale": r_s,
                    "GreenScale": g_s,
                    "BlueScale": b_s,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append(
            {
                "op": "AnamorphicFlare",
                "source": "Gain",
                "name": f"Anamorphic Flare ({tint_key.title()})",
                "default": a_gain,
            }
        )
        prev_op = "AnamorphicFlare"
        x_pos += step_x

    # 4. Volumetric Rays (Luma Key + DirectionalBlur Zoom + Screen Merge)
    rays = stack["volumetric_rays"]
    if rays.get("enabled"):
        r_blend = clamp(rays.get("blend", 0.22), 0.0, 0.60)
        r_len = clamp(rays.get("blur_length", 0.12), 0.02, 0.35)
        tools.extend(
            _render_tool(
                "RaysKey",
                "BrightnessContrast",
                {
                    "Lift": clamp(rays.get("key_lift", -0.70), -0.95, -0.30),
                    "Gain": clamp(rays.get("key_gain", 2.0), 1.0, 3.0),
                    "ClipBlack": 1,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, -49.5),
            )
        )
        tools.extend(
            _render_tool(
                "RaysBlur",
                "DirectionalBlur",
                {
                    "Type": 3,
                    "Length": r_len,
                    "Input": {"_link": ("RaysKey", "Output")},
                },
                (x_pos + step_x, -49.5),
            )
        )
        tools.extend(
            _render_tool(
                "RaysMerge",
                "Merge",
                {
                    "ApplyMode": {"_fuid": "Screen"},
                    "Blend": r_blend,
                    "Background": {"_link": (prev_op, "Output")},
                    "Foreground": {"_link": ("RaysBlur", "Output")},
                },
                (x_pos + step_x, 16.5),
            )
        )
        controls.append({"op": "RaysMerge", "source": "Blend", "name": "Volumetric Light Rays", "default": r_blend})
        prev_op = "RaysMerge"
        x_pos += step_x * 2

    # 5. Exponential Strobe / Cryo Flash
    strobe = stack["strobe_flash"]
    if strobe.get("enabled"):
        active_hits = hits if hits else [min(total_f - 6, max(12, total_f // 2))]
        st_int = clamp(strobe.get("intensity", 0.28), 0.05, 0.55)
        st_decay = clamp(strobe.get("decay", 0.50), 0.15, 1.5)
        st_blend = clamp(strobe.get("blend", 0.75), 0.0, 1.0)
        pulse = _exp_pulse_sum(active_hits, st_decay)
        tools.extend(
            _render_tool(
                "StrobeFlash",
                "BrightnessContrast",
                {
                    "Gain": {"value": 1.0, "_expr": f"1 + {_fmt_num(st_int)}*{pulse}"},
                    "Blend": st_blend,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append({"op": "StrobeFlash", "source": "Blend", "name": "Beat Strobe Flash", "default": st_blend})
        prev_op = "StrobeFlash"
        x_pos += step_x

    # 6. Beat Shake & Punch-Zoom (Transform with Edges = 3 ALWAYS)
    shk = stack["beat_shake"]
    if shk.get("enabled"):
        ambient = bool(shk.get("ambient_drift", False))
        amp = clamp(shk.get("shake_amp", 0.013), 0.001, 0.035)
        ang = clamp(shk.get("angle_amp", 1.2), 0.0, 4.0)
        zoom_p = clamp(shk.get("zoom_punch", 0.038), 0.0, 0.12)
        base_z = clamp(shk.get("base_zoom", 1.0), 1.0, 1.05)
        decay = clamp(shk.get("decay", 0.35), 0.12, 1.2)
        s_blend = clamp(shk.get("blend", 0.90), 0.0, 1.0)

        x_terms: list[str] = []
        y_terms: list[str] = []
        a_terms: list[str] = []
        z_terms: list[str] = [_fmt_num(base_z)]

        if ambient:
            # Fusion `time` is measured in frames (e.g. 24 fps), NOT seconds:
            # 0.047 rad/f (~0.18 Hz, 5.6s cycle), 0.057 rad/f (~0.22 Hz, 4.6s cycle),
            # and 0.039 rad/f (~0.15 Hz, 6.7s cycle) yield smooth handheld breathing without tremor.
            x_terms.append("sin(time*0.047)*0.0028")
            y_terms.append("cos(time*0.057)*0.0022")
            a_terms.append("sin(time*0.039)*0.18")

        if hits:
            pulse = _exp_pulse_sum(hits, decay)
            x_terms.append(f"sin(time*13.7)*{_fmt_num(amp)}*{pulse}")
            y_terms.append(f"cos(time*15.1)*{_fmt_num(amp)}*{pulse}")
            if ang > 0:
                a_terms.append(f"sin(time*11.3)*{_fmt_num(ang)}*{pulse}")
            if zoom_p > 0:
                z_terms.append(f"{_fmt_num(zoom_p)}*{pulse}")
        elif not ambient:
            # Periodic fallback pulse so reusable master macros work even with zero fixed hits
            x_terms.append(f"sin(time*11.7)*{_fmt_num(amp * 0.6)}*exp(-abs(time%24-12)*0.45)")
            y_terms.append(f"cos(time*13.3)*{_fmt_num(amp * 0.6)}*exp(-abs(time%24-12)*0.45)")
            if zoom_p > 0:
                z_terms.append(f"{_fmt_num(zoom_p * 0.6)}*exp(-abs(time%24-12)*0.45)")

        center_expr = f"Point(0.5 + {' + '.join(x_terms)}, 0.5 + {' + '.join(y_terms)})"
        angle_expr = " + ".join(a_terms) if a_terms else "0"
        size_expr = " + ".join(z_terms)

        tools.extend(
            _render_tool(
                "BeatShake",
                "Transform",
                {
                    "Center": {"value": (0.5, 0.5), "_expr": center_expr},
                    "Angle": {"value": 0, "_expr": angle_expr},
                    "Size": {"value": base_z, "_expr": size_expr},
                    "Edges": 3,
                    "Blend": s_blend,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        hit_label = f" (f{', f'.join(str(f) for f in hits[:4])})" if hits else ""
        controls.append(
            {"op": "BeatShake", "source": "Blend", "name": f"Beat Impact Shake{hit_label}", "default": s_blend}
        )
        prev_op = "BeatShake"
        x_pos += step_x

    # 7. 2-Frame Snare Flash (Background + Merge on exact beat frames)
    snare = stack["snare_flash"]
    if snare.get("enabled"):
        active_hits = hits if hits else [min(total_f - 6, max(12, total_f // 2))]
        r, g, b = hex_to_rgb01(str(snare.get("color_hex", "#D6D0C5")))
        span = max(1, min(4, int(snare.get("flash_frames", 2))))
        f_blend = clamp(snare.get("blend", 1.0), 0.0, 1.0)
        cond = _flash_window_condition(active_hits, span)

        tools.extend(
            _render_tool(
                "SnareFlashBG",
                "Background",
                {
                    "UseFrameFormatSettings": 1,
                    "TopLeftRed": r,
                    "TopLeftGreen": g,
                    "TopLeftBlue": b,
                    "TopLeftAlpha": f_blend,
                },
                (x_pos, -49.5),
            )
        )
        tools.extend(
            _render_tool(
                "SnareFlashMerge",
                "Merge",
                {
                    "Blend": {"value": 0.0, "_expr": f"iif({cond}, 1.0, 0.0)"},
                    "Background": {"_link": (prev_op, "Output")},
                    "Foreground": {"_link": ("SnareFlashBG", "Output")},
                },
                (x_pos, 16.5),
            )
        )
        hit_label = f" (f{', f'.join(str(f) for f in active_hits[:4])})"
        controls.append(
            {
                "op": "SnareFlashBG",
                "source": "TopLeftAlpha",
                "name": f"Snare Flash{hit_label}",
                "default": f_blend,
            }
        )
        prev_op = "SnareFlashMerge"
        x_pos += step_x

    # 8. Impact Radial Shockwave Blur
    imp = stack["impact_blur"]
    if imp.get("enabled"):
        active_hits = hits if hits else [min(total_f - 6, max(12, total_f // 2))]
        i_len = clamp(imp.get("length", 0.05), 0.01, 0.14)
        i_decay = clamp(imp.get("decay", 0.42), 0.15, 1.5)
        i_blend = clamp(imp.get("blend", 0.65), 0.0, 1.0)
        pulse = _exp_pulse_sum(active_hits, i_decay)
        tools.extend(
            _render_tool(
                "ImpactShockBlur",
                "DirectionalBlur",
                {
                    "Type": 3,
                    "Length": {"value": 0.0, "_expr": f"{_fmt_num(i_len)}*{pulse}"},
                    "Blend": i_blend,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append(
            {"op": "ImpactShockBlur", "source": "Blend", "name": "Impact Shockwave Blur", "default": i_blend}
        )
        prev_op = "ImpactShockBlur"
        x_pos += step_x

    # 9. End-of-Clip Whip-Zoom Surge (quadratic ramp from start_f -> total_f for snappy acceleration)
    whip = stack["whip_zoom"]
    if whip.get("enabled"):
        ramp = max(6, min(48, int(whip.get("ramp_frames", 14))))
        start_f = max(0, total_f - ramp)
        w_zoom = clamp(whip.get("zoom_amount", 0.16), 0.03, 0.35)
        w_blur = clamp(whip.get("blur_amount", 0.08), 0.01, 0.18)
        w_blend = clamp(whip.get("blend", 0.90), 0.0, 1.0)
        # Normalized progress squared ((time-start_f)/ramp)^2 eases in slowly then whips fast.
        quad = f"((time-{start_f})/{ramp})*((time-{start_f})/{ramp})"

        tools.extend(
            _render_tool(
                "WhipZoomXform",
                "Transform",
                {
                    "Size": {"value": 1.0, "_expr": f"1.0 + iif(time>{start_f}, {quad}*{_fmt_num(w_zoom)}, 0)"},
                    "Edges": 3,
                    "Blend": w_blend,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        tools.extend(
            _render_tool(
                "WhipZoomBlur",
                "DirectionalBlur",
                {
                    "Type": 3,
                    "Length": {"value": 0.0, "_expr": f"iif(time>{start_f}, {quad}*{_fmt_num(w_blur)}, 0)"},
                    "Blend": w_blend,
                    "Input": {"_link": ("WhipZoomXform", "Output")},
                },
                (x_pos + step_x, 16.5),
            )
        )
        controls.append({"op": "WhipZoomXform", "source": "Blend", "name": "End Whip-Zoom Surge", "default": w_blend})
        prev_op = "WhipZoomBlur"
        x_pos += step_x * 2

    # 10. End-of-Clip Film Burn / Light Leak
    burn = stack["film_burn"]
    if burn.get("enabled"):
        lead = max(8, min(60, int(burn.get("lead_frames", 22))))
        b_start = max(0, total_f - lead)
        d_start = max(0, total_f - max(6, lead - 2))
        b_gain = clamp(burn.get("burn_gain", 0.90), 0.20, 1.25)
        d_gain = clamp(burn.get("daylight_flash_gain", 0.50), 0.10, 0.90)
        b_blend = clamp(burn.get("blend", 0.88), 0.0, 1.0)
        quad_b = f"((time-{b_start})/{lead})*((time-{b_start})/{lead})"
        quad_d = f"((time-{d_start})/{max(6, lead - 2)})*((time-{d_start})/{max(6, lead - 2)})"

        tools.extend(
            _render_tool(
                "FilmBurnGlow",
                "SoftGlow",
                {
                    "Threshold": 0.68,
                    "Gain": {"value": 0.12, "_expr": f"0.10 + iif(time>{b_start}, {quad_b}*{_fmt_num(b_gain)}, 0)"},
                    "XGlowSize": {"value": 16, "_expr": f"16 + iif(time>{b_start}, ((time-{b_start})/{lead})*36, 0)"},
                    "ColorScale": 1,
                    "RedScale": 1.45,
                    "GreenScale": 0.95,
                    "BlueScale": 0.55,
                    "Blend": b_blend,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        tools.extend(
            _render_tool(
                "DaylightBurnFlash",
                "BrightnessContrast",
                {
                    "Gain": {"value": 1.0, "_expr": f"1.0 + iif(time>{d_start}, {quad_d}*{_fmt_num(d_gain)}, 0)"},
                    "Blend": b_blend,
                    "Input": {"_link": ("FilmBurnGlow", "Output")},
                },
                (x_pos + step_x, 16.5),
            )
        )
        controls.append({"op": "FilmBurnGlow", "source": "Blend", "name": "Film Burn Light Leak", "default": b_blend})
        prev_op = "DaylightBurnFlash"
        x_pos += step_x * 2

    # 11. Vignette (Inverted EllipseMask + BrightnessContrast)
    vig = stack["vignette"]
    if vig.get("enabled"):
        v_blend = clamp(vig.get("blend", 0.60), 0.0, 1.0)
        v_gain = clamp(vig.get("darkness_gain", 0.55), 0.15, 0.95)
        tools.extend(
            _render_tool(
                "VignetteMask",
                "EllipseMask",
                {
                    "Invert": 1,
                    "SoftEdge": clamp(vig.get("soft_edge", 0.28), 0.05, 0.55),
                    "Width": clamp(vig.get("width", 1.05), 0.60, 1.40),
                    "Height": clamp(vig.get("height", 1.05), 0.60, 1.40),
                    "Center": (0.5, 0.5),
                },
                (x_pos, -49.5),
            )
        )
        tools.extend(
            _render_tool(
                "VignetteGrade",
                "BrightnessContrast",
                {
                    "Gain": v_gain,
                    "Blend": v_blend,
                    "EffectMask": {"_link": ("VignetteMask", "Mask")},
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append({"op": "VignetteGrade", "source": "Blend", "name": "Cinematic Vignette", "default": v_blend})
        prev_op = "VignetteGrade"
        x_pos += step_x

    # 12. Chromatic Aberration (Transform Edges=3 + singular ChannelBoolean red-channel offset)
    ca = stack["chromatic_aberration"]
    if ca.get("enabled"):
        shift = clamp(ca.get("shift_size", 1.0032), 1.0005, 1.012)
        ca_blend = clamp(ca.get("blend", 0.72), 0.0, 1.0)
        pulse_on = bool(ca.get("pulse_on_hits", True)) and bool(hits)
        pulse_amt = clamp(ca.get("pulse_amount", 0.0055), 0.0, 0.015)

        if pulse_on and pulse_amt > 0:
            ca_size_input: Any = {
                "value": shift,
                "_expr": f"{_fmt_num(shift)} + {_fmt_num(pulse_amt)}*{_exp_pulse_sum(hits, 0.40)}",
            }
        else:
            ca_size_input = shift

        tools.extend(
            _render_tool(
                "CA_Shift",
                "Transform",
                {
                    "Size": ca_size_input,
                    "Edges": 3,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, -49.5),
            )
        )
        # Fusion Free requires singular "ChannelBoolean" (ToRed=5 pulls Red from Foreground CA_Shift;
        # Green/Blue/Alpha remain locked to Background for clean lens fringe separation).
        tools.extend(
            _render_tool(
                "CA_Merge",
                "ChannelBoolean",
                {
                    "ToRed": 5,
                    "ToGreen": 1,
                    "ToBlue": 2,
                    "ToAlpha": 3,
                    "Blend": ca_blend,
                    "Background": {"_link": (prev_op, "Output")},
                    "Foreground": {"_link": ("CA_Shift", "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append({"op": "CA_Merge", "source": "Blend", "name": "Chromatic Aberration", "default": ca_blend})
        prev_op = "CA_Merge"
        x_pos += step_x

    # 13. 35mm 400T Film Grain (Always last in chain for authentic organic overlay)
    gr = stack["film_grain"]
    if gr.get("enabled"):
        g_str = clamp(gr.get("strength", 0.026), 0.005, 0.08)
        g_size = clamp(gr.get("size", 1.18), 0.5, 2.5)
        g_rough = clamp(gr.get("roughness", 0.55), 0.1, 1.0)
        g_blend = clamp(gr.get("blend", 0.38), 0.0, 1.0)
        tools.extend(
            _render_tool(
                "Grain35mm",
                "FilmGrain",
                {
                    "MasterStrength": g_str,
                    "MasterSize": g_size,
                    "MasterRoughness": g_rough,
                    "Blend": g_blend,
                    "Input": {"_link": (prev_op, "Output")},
                },
                (x_pos, 16.5),
            )
        )
        controls.append({"op": "Grain35mm", "source": "MasterStrength", "name": "35mm Grain Strength", "default": g_str})
        controls.append({"op": "Grain35mm", "source": "Blend", "name": "35mm Grain Blend", "default": g_blend})
        prev_op = "Grain35mm"

    lua_text = _render_macro(
        macro_name=macro_name,
        instance_inputs=controls,
        output_op=prev_op,
        tools_lines=tools,
        main_input_op="FilmGrade",
    )
    issues = validate_setting_lua(lua_text)
    if issues:
        raise ValueError(f"Compiled macro {macro_name} failed validation: {'; '.join(issues)}")
    logger.debug("Compiled effect macro '%s' (%d bytes, %d hits, %d controls)", macro_name, len(lua_text), len(hits), len(controls))
    return lua_text


# === 4. TITLE MACRO COMPILER ===


def compile_title_macro(
    macro_name: str,
    title: str,
    subtitle: str = "BIZMARKE — THE BLACK SIGNAL",
    style: str = "black_signal",
    accent_hex: str = "#BC151D",
    duration_frames: int = 96,
) -> str:
    """Compile a Resolve Free Edit Page Title `.setting` macro (frame-0 safe, Open Sans)."""
    r_acc, g_acc, b_acc = hex_to_rgb01(accent_hex)
    dur_f = max(24, int(duration_frames))
    is_doc = (style or "").lower() == "documentary"

    tools: list[str] = []
    # Transparent canvas for overlay titles (black_signal) or deep dark canvas (documentary).
    # UseFrameFormatSettings=1 ensures titles scale automatically on 720p, 1080p, or 4K timelines.
    tools.extend(
        _render_tool(
            "BaseCanvas",
            "Background",
            {
                "UseFrameFormatSettings": 1,
                "TopLeftRed": 0.02 if is_doc else 0,
                "TopLeftGreen": 0.02 if is_doc else 0,
                "TopLeftBlue": 0.025 if is_doc else 0,
                "TopLeftAlpha": 1 if is_doc else 0,
            },
            (-330, 16.5),
            ctrl_w_zoom=True,
        )
    )

    tools.extend(
        _render_tool(
            "BandMask",
            "RectangleMask",
            {
                "SoftEdge": 0.14,
                "Width": 1.1,
                "Height": 0.34,
                "Center": (0.5, 0.5),
            },
            (-220, -115.5),
        )
    )
    tools.extend(
        _render_tool(
            "DarkBand",
            "Background",
            {
                "UseFrameFormatSettings": 1,
                "TopLeftRed": 0.02,
                "TopLeftGreen": 0.02,
                "TopLeftBlue": 0.025,
                "TopLeftAlpha": 0.85,
                "EffectMask": {"_link": ("BandMask", "Mask")},
            },
            (-220, -49.5),
        )
    )
    tools.extend(
        _render_tool(
            "DarkBandMerge",
            "Merge",
            {
                "Blend": 0.72,
                "Background": {"_link": ("BaseCanvas", "Output")},
                "Foreground": {"_link": ("DarkBand", "Output")},
            },
            (-220, 16.5),
        )
    )
    tools.extend(
        _render_tool(
            "AccentRuleMask",
            "RectangleMask",
            {
                "SoftEdge": 0.002,
                "Width": 0.44,
                "Height": 0.005,
                "Center": (0.5, 0.465),
            },
            (-110, -115.5),
        )
    )
    tools.extend(
        _render_tool(
            "AccentRule",
            "Background",
            {
                "UseFrameFormatSettings": 1,
                "TopLeftRed": r_acc,
                "TopLeftGreen": g_acc,
                "TopLeftBlue": b_acc,
                "TopLeftAlpha": 1,
                "EffectMask": {"_link": ("AccentRuleMask", "Mask")},
            },
            (-110, -49.5),
        )
    )
    tools.extend(
        _render_tool(
            "MergeRule",
            "Merge",
            {
                "Background": {"_link": ("DarkBandMerge", "Output")},
                "Foreground": {"_link": ("AccentRule", "Output")},
            },
            (-110, 16.5),
        )
    )
    tools.extend(
        _render_tool(
            "MainTitle",
            "TextPlus",
            {
                "UseFrameFormatSettings": 1,
                "Center": (0.5, 0.545),
                "StyledText": str(title or "UNTITLED"),
                "Font": "Open Sans",
                "Style": "Bold",
                "Size": 0.095,
                "CharacterSpacing": 1.16,
                "Red1": 0.839,
                "Green1": 0.816,
                "Blue1": 0.773,
            },
            (0, -49.5),
        )
    )
    tools.extend(
        _render_tool(
            "MergeMain",
            "Merge",
            {
                "Background": {"_link": ("MergeRule", "Output")},
                "Foreground": {"_link": ("MainTitle", "Output")},
            },
            (0, 16.5),
        )
    )
    tools.extend(
        _render_tool(
            "SubTitle",
            "TextPlus",
            {
                "UseFrameFormatSettings": 1,
                "Center": (0.5, 0.405),
                "StyledText": str(subtitle or ""),
                "Font": "Open Sans",
                "Style": "Regular",
                "Size": 0.036,
                "CharacterSpacing": 1.38,
                "Red1": 0.76,
                "Green1": 0.73,
                "Blue1": 0.69,
            },
            (110, -49.5),
        )
    )
    tools.extend(
        _render_tool(
            "MergeSub",
            "Merge",
            {
                "Background": {"_link": ("MergeMain", "Output")},
                "Foreground": {"_link": ("SubTitle", "Output")},
            },
            (110, 16.5),
        )
    )
    tools.extend(
        _render_tool(
            "TitleGlow",
            "SoftGlow",
            {
                "Threshold": 0.45,
                "Gain": 0.34,
                "XGlowSize": 18,
                "Input": {"_link": ("MergeSub", "Output")},
            },
            (220, 16.5),
        )
    )
    # Slow push-in (0.98 -> 1.03) plus a subtle frame-0 impact settle (never fades Gain to 0
    # so Resolve's Toolbox hover preview and frame 0 always show crisp readable text).
    tools.extend(
        _render_tool(
            "TitleMotion",
            "Transform",
            {
                "Size": {
                    "value": 1.0,
                    "_expr": f"0.98 + min(time, {dur_f})/{dur_f}*0.05 + 0.035*exp(-time*0.45)",
                },
                "Edges": 3,
                "Input": {"_link": ("TitleGlow", "Output")},
            },
            (330, 16.5),
        )
    )

    controls = [
        {"op": "MainTitle", "source": "StyledText", "name": "Main Title"},
        {"op": "SubTitle", "source": "StyledText", "name": "Subtitle / Brand"},
        {"op": "MainTitle", "source": "Size", "name": "Title Size", "default": 0.095},
        {"op": "DarkBandMerge", "source": "Blend", "name": "Center Shadow Band", "default": 0.72},
        {"op": "TitleGlow", "source": "Gain", "name": "Title Glow", "default": 0.34},
    ]
    lua_text = _render_macro(
        macro_name=macro_name,
        instance_inputs=controls,
        output_op="TitleMotion",
        tools_lines=tools,
        main_input_op=None,
    )
    issues = validate_setting_lua(lua_text)
    if issues:
        raise ValueError(f"Compiled title macro {macro_name} failed validation: {'; '.join(issues)}")
    logger.debug("Compiled title macro '%s' (%d bytes, style=%s, dur=%df)", macro_name, len(lua_text), style, dur_f)
    return lua_text


# === 5. STATIC LUA VALIDATOR & BATCH COMPILERS ===


def validate_setting_lua(lua_text: str) -> list[str]:
    """Run static safety validation against Resolve Free Fusion `.setting` rules."""
    issues: list[str] = []
    if not lua_text or not lua_text.strip():
        return ["Empty .setting file"]
    if "Tools = ordered()" not in lua_text:
        issues.append("Missing `Tools = ordered()` block")
    if "ActiveTool = " not in lua_text:
        issues.append("Missing `ActiveTool` declaration")
    for banned in BANNED_STUDIO_PATTERNS:
        if banned in lua_text:
            issues.append(f"Forbidden pattern detected: {banned}")

    # Quote- and escape-aware brace depth scan so braces inside StyledText strings don't false-fail.
    depth = 0
    in_str = False
    escaped = False
    for ch in lua_text:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    issues.append("Unbalanced closing brace `}`")
                    break
    if depth != 0:
        issues.append(f"Unbalanced braces (net depth {depth})")

    # Verify Transform blocks have Edges = Input { Value = 3, }
    for match in re.finditer(r"=\s*Transform\s*\{(.*?)\n\t\t\t\t\},", lua_text, flags=re.DOTALL):
        if "Edges = Input { Value = 3, }" not in match.group(1):
            issues.append("Transform node missing `Edges = Input { Value = 3, }` mirror lock")

    return issues


def compile_hook_macros(hook_spec: dict[str, Any]) -> dict[str, str]:
    """Compile all per-shot Effects and optional Title Card for a `hook.json` spec.

    Returns a mapping `{posix_archive_path: lua_text}` ready for `.drfx` packaging.
    """
    pack_name = sanitize_slug(hook_spec.get("pack_name") or hook_spec.get("slug") or "Hook_Pack")
    fps = float(hook_spec.get("timeline", {}).get("fps", 24.0))
    files: dict[str, str] = {}
    logger.info("Compiling Fusion macros for pack '%s' (%d shot(s), fps=%g)", pack_name, len(hook_spec.get("shots") or []), fps)

    for shot in hook_spec.get("shots") or []:
        idx = int(shot.get("index", 1))
        label = sanitize_slug(shot.get("macro_label") or f"Shot{idx}_{shot.get('preset', 'Look')}")
        file_stem = f"{idx:02d}_{label}"
        macro_id = sanitize_lua_identifier(f"{pack_name}_{file_stem}")
        lua_text = compile_effect_macro(
            macro_name=macro_id,
            fx_stack=shot.get("fx_stack") or get_preset_stack(shot.get("preset", "PAINLESS")),
            hit_frames=shot.get("hit_frames") or [],
            total_frames=int(shot.get("frames", 240)),
        )
        rel_path = f"Edit/Effects/{pack_name}/{file_stem}.setting"
        files[rel_path] = lua_text
        shot["compiled_effect_name"] = file_stem
        shot["compiled_effect_path"] = rel_path

    tc = hook_spec.get("title_card") or {}
    if tc.get("enabled"):
        title_idx = len(hook_spec.get("shots") or []) + 1
        title_stem = f"{title_idx:02d}_{pack_name}_TitleCard"
        title_macro_id = sanitize_lua_identifier(f"{pack_name}_TitleCard")
        dur_frames = max(24, int(round(float(tc.get("duration_sec", 4.0)) * fps)))
        lua_title = compile_title_macro(
            macro_name=title_macro_id,
            title=str(tc.get("title") or hook_spec.get("project_name") or pack_name),
            subtitle=str(tc.get("subtitle") or "BIZMARKE — THE BLACK SIGNAL"),
            style=str(tc.get("style") or "black_signal"),
            accent_hex=str(tc.get("accent_hex") or "#BC151D"),
            duration_frames=dur_frames,
        )
        rel_title = f"Edit/Titles/{pack_name}/{title_stem}.setting"
        files[rel_title] = lua_title
        tc["compiled_title_name"] = title_stem
        tc["compiled_title_path"] = rel_title

    logger.info("Compiled %d total macro file(s) for pack '%s'", len(files), pack_name)
    return files


def compile_master_library_macros(pack_name: str = "337West_Master_FX") -> dict[str, str]:
    """Compile the one-time installable reusable parametric Master FX Library `.drfx`."""
    safe_pack = sanitize_slug(pack_name)
    files: dict[str, str] = {}

    presets_to_export = [
        ("01_337W_PublicExecution_Look", get_preset_stack("PUBLIC_EXECUTION"), []),
        ("02_337W_Painless_Industrial_Look", get_preset_stack("PAINLESS"), [48, 120, 192]),
        ("03_337W_Doc_WarmArena_Look", get_preset_stack("DOC_BTM"), [48, 144]),
        ("04_337W_CleanDaylight_400T", get_preset_stack("CLEAN_DAYLIGHT"), []),
        (
            "05_337W_Anamorphic_Cyan_Streak",
            {
                "film_grade": {"enabled": True, "contrast": 0.04, "saturation": 1.0, "lift": 0.0, "gain": 1.0},
                "anamorphic_flare": {"enabled": True, "tint": "cyan", "threshold": 0.80, "gain": 0.30, "x_glow_size": 74.0, "y_glow_size": 2.0},
                "chromatic_aberration": {"enabled": False},
                "film_grain": {"enabled": False},
            },
            [],
        ),
        (
            "06_337W_Anamorphic_Crimson_Streak",
            {
                "film_grade": {"enabled": True, "contrast": 0.05, "saturation": 1.02, "lift": -0.004, "gain": 1.0},
                "anamorphic_flare": {"enabled": True, "tint": "crimson", "threshold": 0.78, "gain": 0.30, "x_glow_size": 68.0, "y_glow_size": 2.0},
                "chromatic_aberration": {"enabled": False},
                "film_grain": {"enabled": False},
            },
            [],
        ),
        (
            "07_337W_35mm_400T_Grain_CA_Vignette",
            {
                "film_grade": {"enabled": True, "contrast": 0.05, "saturation": 1.02, "lift": -0.004, "gain": 1.0},
                "chromatic_aberration": {"enabled": True, "shift_size": 1.0032, "pulse_on_hits": False, "blend": 0.70},
                "vignette": {"enabled": True, "soft_edge": 0.28, "width": 1.06, "height": 1.06, "darkness_gain": 0.58, "blend": 0.55},
                "film_grain": {"enabled": True, "strength": 0.028, "size": 1.20, "roughness": 0.55, "blend": 0.40},
            },
            [],
        ),
        (
            "08_337W_Handheld_Pulse_Shake",
            {
                "film_grade": {"enabled": True, "contrast": 0.0, "saturation": 1.0, "lift": 0.0, "gain": 1.0},
                "beat_shake": {"enabled": True, "ambient_drift": True, "shake_amp": 0.011, "angle_amp": 0.8, "zoom_punch": 0.03, "decay": 0.38, "base_zoom": 1.02, "blend": 0.85},
                "chromatic_aberration": {"enabled": False},
                "film_grain": {"enabled": False},
            },
            [],
        ),
    ]

    for stem, stack, hits in presets_to_export:
        lua_text = compile_effect_macro(stem, stack, hit_frames=hits, total_frames=240)
        files[f"Edit/Effects/{safe_pack}/{stem}.setting"] = lua_text

    files[f"Edit/Titles/{safe_pack}/09_337W_BlackSignal_TitleCard.setting"] = compile_title_macro(
        macro_name="W337_BlackSignal_TitleCard",
        title="TRACK TITLE",
        subtitle="BIZMARKE — THE BLACK SIGNAL",
        style="black_signal",
        accent_hex="#BC151D",
        duration_frames=96,
    )
    logger.info("Compiled %d total macro file(s) for pack '%s'", len(files), pack_name)
    return files


# === 6. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for every FX module, title card, guardrail, and master library."""
    try:
        # Compile full kitchen-sink macro enabling ALL 13 modules simultaneously
        all_on = {key: {**meta["defaults"], "enabled": True} for key, meta in FX_MODULE_CATALOG.items()}
        all_on["halation"]["gain"] = 9.9  # Must be clamped to <= 0.38
        all_on["beat_shake"]["ambient_drift"] = True
        lua = compile_effect_macro("KitchenSink_Test", all_on, hit_frames=[24, 96, 168], total_frames=240)
        assert validate_setting_lua(lua) == []
        assert "Gain = Input { Value = 0.38, }" in lua
        assert "ChannelBoolean" in lua and "ChannelBooleans" not in lua
        assert "Edges = Input { Value = 3, }" in lua
        # Regression guard: ambient_drift must stay frame-domain smooth (~5s sway), never ~7-9 Hz tremor.
        assert "sin(time*0.047)*0.0028" in lua
        assert "sin(time*1.9)" not in lua and "cos(time*2.3)" not in lua

        title_lua = compile_title_macro("TestTitle", 'PUBLIC "PRETENDERS"', "BIZMARKE — THE BLACK SIGNAL")
        assert validate_setting_lua(title_lua) == []
        assert 'Font = Input { Value = "Open Sans", }' in title_lua
        assert "UseFrameFormatSettings = Input { Value = 1, }" in title_lua

        master = compile_master_library_macros()
        assert len(master) == 9
        for path, body in master.items():
            assert "\\" not in path
            assert validate_setting_lua(body) == []

        # Catch bad Lua in validator
        bad_issues = validate_setting_lua("ChannelBooleans { SubTree = {}")
        assert len(bad_issues) >= 3

        print("[SELFTEST] dveb.fx_compiler: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.fx_compiler selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.fx_compiler: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb native Resolve Free Fusion FX compiler")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
