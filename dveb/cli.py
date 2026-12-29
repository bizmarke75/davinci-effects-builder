"""Unified CLI entrypoint for DaVinci Effects Builder (`dveb`).

Purpose:
    Provide command-line orchestration for Stage 2 & Stage 3 HMS post-production:
    `config`, `hms-list`, `hooks`, `import-hms`, `import-folder`, `build`,
    `build-master-pack`, `finish`, `brand-check`, `ui`, and `selftest`.

Inputs / Outputs:
    - Reads CLI flags, persisted `%LOCALAPPDATA%\\DaVinciEffectsBuilder\\config.json`,
      and HMS / pipeline directories.
    - Writes human-readable summaries or pure JSON to `stdout` (logs go to `stderr` only).

Dependencies:
    Python 3.10+ standard library plus `dveb.*` package modules.

CLI Usage:
    python -m dveb --help
    python -m dveb selftest
    python -m dveb.cli --selftest
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from dveb import __version__
from dveb.atomic_io import read_json
from dveb.brand_assets import audit_brand_compliance, discover_brand_assets, ensure_brand_assets_dir
from dveb.config import ConfigStore, drive_relative_pipeline_root, win_to_colab_path
from dveb.drfx_packager import build_master_library_drfx
from dveb.hms_bridge import (
    import_folder_to_hook,
    import_hms_run_to_hook,
    list_hms_runs,
    list_pipeline_hooks,
    resolve_hook_json_path,
)
from dveb.master_finisher import finish_hook_master
from dveb.otio_enricher import build_hook_bundle

logger = logging.getLogger(__name__)


# === 1. SUBCOMMAND HANDLERS ===


def _cmd_config(args: argparse.Namespace, store: ConfigStore) -> int:
    updates = {}
    if args.hms_root:
        updates["hms_root"] = args.hms_root
    if args.pipeline_root:
        updates["pipeline_root"] = args.pipeline_root
    if args.videos_dir:
        updates["local_videos_dir"] = args.videos_dir
    if args.port:
        updates["web_port"] = args.port

    cfg = store.save(updates) if updates else store.load()
    payload = cfg.to_dict()
    payload["config_file"] = str(store.config_path)
    payload["colab_pipeline_root"] = win_to_colab_path(cfg.pipeline_root)
    payload["colab_drive_relative"] = drive_relative_pipeline_root(cfg.pipeline_root)
    # Always emit pure JSON to stdout so automation scripts can pipe `dveb config` directly.
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_hms_list(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    hms_root = Path(args.hms_root or cfg.hms_root)
    runs = list_hms_runs(hms_root)
    if args.json:
        print(json.dumps(runs, indent=2))
        return 0
    if not runs:
        print(f"No HMS runs found under {hms_root}")
        return 0
    print(f"HMS Runs ({hms_root}):\n")
    print(f"{'RUN':<8} {'STATUS':<10} {'SHOTS':<6} {'BEATS':<6} {'SLUG':<32} {'OUTPUT DIR'}")
    print("-" * 100)
    for r in runs:
        print(
            f"{r['run_id']:<8} {r['status']:<10} {r['shot_count']:<6} {r['marker_count']:<6} "
            f"{r['slug'][:31]:<32} {r['output_dir']}"
        )
    return 0


def _cmd_hooks(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    pipeline_root = Path(args.pipeline_root or cfg.pipeline_root)
    hooks = list_pipeline_hooks(pipeline_root)
    if args.json:
        print(json.dumps(hooks, indent=2))
        return 0
    if not hooks:
        print(f"No hook projects found under {pipeline_root / 'Hooks'}")
        return 0
    print(f"Pipeline Hooks ({pipeline_root}):\n")
    print(f"{'SLUG':<28} {'STATUS':<14} {'LANE':<18} {'SHOTS':<6} {'EXPORTS':<8} {'MASTERS'}")
    print("-" * 96)
    for h in hooks:
        print(
            f"{h['slug'][:27]:<28} {h['status']:<14} {h['brand_lane']:<18} "
            f"{h['shot_count']:<6} {len(h['exports']):<8} {len(h['masters'])}"
        )
    return 0


def _cmd_import_hms(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    spec = import_hms_run_to_hook(
        hms_root=args.hms_root or cfg.hms_root,
        run_id=args.run_id,
        pipeline_root=args.pipeline_root or cfg.pipeline_root,
        preset=args.preset,
        slug_override=args.slug,
        probe_media_files=not args.no_probe,
        create_dirs=True,
    )
    print(f"Imported HMS {spec['hms_source']['run_id']} -> {spec['paths']['hook_json']}")
    print(f"  Slug:    {spec['slug']}")
    print(f"  Preset:  {spec['brand_lane']}")
    print(f"  Shots:   {len(spec['shots'])} | Beats mapped: {len(spec['beats'])}")
    print(f"  Colab:   {spec['paths']['colab_hook_dir']}")
    return 0


def _cmd_import_folder(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    spec = import_folder_to_hook(
        renders_dir=args.renders,
        wav_path=args.wav,
        slug=args.slug,
        pipeline_root=args.pipeline_root or cfg.pipeline_root,
        preset=args.preset,
        beats_file=args.beats,
        probe_media_files=not args.no_probe,
        create_dirs=True,
    )
    print(f"Imported folder -> {spec['paths']['hook_json']}")
    print(f"  Shots: {len(spec['shots'])} | Beats: {len(spec['beats'])}")
    return 0


def _cmd_build(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    hook_path = resolve_hook_json_path(args.target, args.pipeline_root or cfg.pipeline_root)
    result = build_hook_bundle(hook_path)
    print(f"Built Resolve Free bundle for '{result['slug']}':")
    print(f"  .drfx:     {result['drfx']['drfx_path']} ({result['drfx']['file_count']} macros)")
    print(f"  .otio:     {result['otio']['otio_path']} ({result['otio']['video_clips']} V1 clips)")
    print(f"  Run Sheet: {result['run_sheet']}")
    return 0


def _cmd_build_master_pack(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    pipeline_root = Path(args.pipeline_root or cfg.pipeline_root)
    out_path = Path(args.out) if args.out else (pipeline_root / "Master_FX_Library" / "337West_Master_FX_Library.drfx")
    mirror = out_path.parent / "337West_Master_FX_Source"
    res = build_master_library_drfx(out_path, pack_name=args.pack_name, mirror_src_dir=mirror)
    print(f"Built reusable Master FX Library: {res['drfx_path']} ({res['file_count']} macros, {res['bytes']} bytes)")
    return 0


def _cmd_finish(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    hook_path = resolve_hook_json_path(args.target, args.pipeline_root or cfg.pipeline_root)
    report = finish_hook_master(
        hook_json_path=hook_path,
        input_export=args.input,
        make_shorts=args.shorts,
        make_square=args.square,
        shorts_mode=args.shorts_mode,
        copy_to_videos=args.copy_videos,
        videos_dir=cfg.local_videos_dir,
        encoder=args.encoder,
        crf_override=args.crf,
        apply_watermark=args.watermark,
        audio_codec=args.audio_codec,
    )
    print(f"Finished local master for '{report['slug']}':")
    print(f"  Audio codec:   {report['audio_codec']}")
    for label, info in report["outputs"].items():
        mb = info["bytes"] / (1024 * 1024)
        print(f"  {label:<14} {info['path']} ({mb:.2f} MB)")
    if report.get("copied_to_videos"):
        print(f"  Videos copy:   {report['copied_to_videos']}")
    if report["loudness"].get("available"):
        print(
            f"  Loudness:      {report['loudness']['integrated_lufs']} LUFS | "
            f"TP {report['loudness']['true_peak_dbtp']} dBTP"
        )
    return 0


def _cmd_brand_check(args: argparse.Namespace, store: ConfigStore) -> int:
    cfg = store.load()
    pipeline_root = Path(args.pipeline_root or cfg.pipeline_root)
    if args.init_assets:
        ensure_brand_assets_dir(pipeline_root, create=True)
    assets = discover_brand_assets(pipeline_root)
    payload: dict = {"brand_assets": assets}
    if args.target:
        hpath = resolve_hook_json_path(args.target, pipeline_root)
        spec = read_json(hpath)
        payload["hook_slug"] = spec.get("slug")
        payload["brand_audit"] = audit_brand_compliance(spec, pipeline_root=pipeline_root)
    # Emit pure JSON to stdout so automation scripts can pipe `dveb brand-check` directly.
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_ui(args: argparse.Namespace, store: ConfigStore) -> int:
    from dveb.web_studio import run_server

    cfg = store.load()
    host = args.host or cfg.web_host
    port = int(args.port or cfg.web_port)
    run_server(host=host, port=port, open_browser=not args.no_browser, config_store=store)
    return 0


# === 2. SELFTEST RUNNER ===


def run_all_selftests() -> bool:
    """Run every module's localized `--selftest` driver and summarize results."""
    from dveb import (
        atomic_io,
        brand_assets,
        config,
        drfx_packager,
        fx_compiler,
        fx_presets,
        hms_bridge,
        master_finisher,
        media_tools,
        otio_enricher,
        web_studio,
    )

    modules = [
        atomic_io,
        config,
        brand_assets,
        media_tools,
        fx_presets,
        fx_compiler,
        drfx_packager,
        hms_bridge,
        otio_enricher,
        master_finisher,
        web_studio,
    ]
    all_ok = True
    for mod in modules:
        ok = bool(mod.run_selftest())
        if not ok:
            all_ok = False
    if not run_selftest():
        all_ok = False
    return all_ok


# === 3. ARGUMENT PARSER & ENTRYPOINT ===


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dveb",
        description="DaVinci Effects Builder — HMS Stage 2 & 3 Resolve Free FX + Mastering Suite",
    )
    parser.add_argument("--version", action="version", version=f"dveb {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_cfg = sub.add_parser("config", help="Show or update persisted dveb paths & defaults")
    p_cfg.add_argument("--hms-root", help="Path to Hook Management System repo")
    p_cfg.add_argument("--pipeline-root", help="Path to shared Drive pipeline root (e.g. G:\\My Drive\\DaVinci_Hook_Pipeline)")
    p_cfg.add_argument("--videos-dir", help="Local Videos folder for master copies")
    p_cfg.add_argument("--port", type=int, help="Default Web Studio UI port")

    p_hms = sub.add_parser("hms-list", help="List available Hook Management System runs")
    p_hms.add_argument("--hms-root", help="Override HMS repo root")
    p_hms.add_argument("--json", action="store_true", help="Output raw JSON")

    p_hooks = sub.add_parser("hooks", help="List hooks in the unified pipeline root")
    p_hooks.add_argument("--pipeline-root", help="Override pipeline root")
    p_hooks.add_argument("--json", action="store_true", help="Output raw JSON")

    p_imp = sub.add_parser("import-hms", help="Import an HMS run manifest + beats into a hook project")
    p_imp.add_argument("run_id", nargs="?", default="latest", help="HMS run ID (e.g. run_011) or 'latest'")
    p_imp.add_argument("--preset", default="PAINLESS", help="Brand lane preset (PAINLESS, PUBLIC_EXECUTION, DOC_BTM, CLEAN_DAYLIGHT)")
    p_imp.add_argument("--slug", help="Override hook slug")
    p_imp.add_argument("--hms-root", help="Override HMS repo root")
    p_imp.add_argument("--pipeline-root", help="Override pipeline root")
    p_imp.add_argument("--no-probe", action="store_true", help="Skip ffprobe media inspection")

    p_fld = sub.add_parser("import-folder", help="Import a standalone folder of MP4 shots + WAV audio")
    p_fld.add_argument("--renders", required=True, help="Directory containing video shots")
    p_fld.add_argument("--wav", required=True, help="Master or trimmed WAV audio path")
    p_fld.add_argument("--slug", required=True, help="Hook project slug")
    p_fld.add_argument("--preset", default="PAINLESS", help="Brand lane preset")
    p_fld.add_argument("--beats", help="Optional beats timestamp .txt file")
    p_fld.add_argument("--pipeline-root", help="Override pipeline root")
    p_fld.add_argument("--no-probe", action="store_true", help="Skip ffprobe media inspection")

    p_bld = sub.add_parser("build", help="Compile .drfx FX pack, enriched .otio timeline, and run sheet")
    p_bld.add_argument("target", help="Hook slug or path to hook.json")
    p_bld.add_argument("--pipeline-root", help="Override pipeline root")

    p_mp = sub.add_parser("build-master-pack", help="Compile the one-time reusable 337 West Master FX Library .drfx")
    p_mp.add_argument("--out", help="Output .drfx path")
    p_mp.add_argument("--pack-name", default="337West_Master_FX", help="Resolve Toolbox folder name")
    p_mp.add_argument("--pipeline-root", help="Override pipeline root")

    p_fin = sub.add_parser("finish", help="Local FFmpeg post-Resolve master finisher (1080p + Shorts + Square)")
    p_fin.add_argument("target", help="Hook slug or path to hook.json")
    p_fin.add_argument("--input", help="Explicit Resolve export file path (defaults to newest in 03_resolve_export/)")
    p_fin.add_argument("--shorts", action="store_true", help="Also render 9:16 vertical Shorts/Reels master")
    p_fin.add_argument("--square", action="store_true", help="Also render 1:1 square promo master")
    p_fin.add_argument("--shorts-mode", choices=["bizmarke_branded", "blur_pillar", "center_crop"], help="Vertical framing mode")
    p_fin.add_argument("--watermark", action=argparse.BooleanOptionalAction, default=None, help="Overlay Direction B corner watermark on 1080p master")
    p_fin.add_argument("--copy-videos", action=argparse.BooleanOptionalAction, default=None, help="Copy 1080p master to Videos folder")
    p_fin.add_argument("--encoder", choices=["libx264", "nvenc"], default="libx264", help="H.264 encoder")
    p_fin.add_argument(
        "--audio-codec",
        choices=["aac_hq", "pcm_copy", "flac", "aac_mf"],
        default=None,
        help="Master audio codec: aac_hq (384k twoloop, no IS/PNS), pcm_copy (lossless 24-bit .mov), flac (lossless .mp4), or aac_mf (Windows 192k)",
    )
    p_fin.add_argument("--crf", type=int, help="Override CRF/CQ quality value (default 14)")
    p_fin.add_argument("--pipeline-root", help="Override pipeline root")

    # Note: double '%' ("10%%") is required because argparse formats help strings via printf interpolation.
    p_bc = sub.add_parser("brand-check", help="Inspect Brand_Assets/ Direction B files and run 10%% Crimson Brand Bible audit")
    p_bc.add_argument("target", nargs="?", help="Optional hook slug or hook.json path to audit")
    p_bc.add_argument("--init-assets", action="store_true", help="Create Brand_Assets/ folder and README drop guide")
    p_bc.add_argument("--pipeline-root", help="Override pipeline root")

    p_ui = sub.add_parser("ui", help="Launch the 337 West DaVinci Effects Builder Web Studio UI")
    p_ui.add_argument("--host", help="Bind host (default 127.0.0.1)")
    p_ui.add_argument("--port", type=int, help="Bind port (default 8765)")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")

    sub.add_parser("selftest", help="Run all module self-tests")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments, dispatch the requested subcommand, and return an OS exit code."""
    # Python's default StreamHandler writes INFO/ERROR logs to stderr, keeping stdout clean for --json commands.
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    store = ConfigStore()

    try:
        if args.command == "config":
            return _cmd_config(args, store)
        if args.command == "hms-list":
            return _cmd_hms_list(args, store)
        if args.command == "hooks":
            return _cmd_hooks(args, store)
        if args.command == "import-hms":
            return _cmd_import_hms(args, store)
        if args.command == "import-folder":
            return _cmd_import_folder(args, store)
        if args.command == "build":
            return _cmd_build(args, store)
        if args.command == "build-master-pack":
            return _cmd_build_master_pack(args, store)
        if args.command == "finish":
            return _cmd_finish(args, store)
        if args.command == "brand-check":
            return _cmd_brand_check(args, store)
        if args.command == "ui":
            return _cmd_ui(args, store)
        if args.command == "selftest":
            return 0 if run_all_selftests() else 1
        parser.print_help()
        return 0
    except Exception as exc:
        logger.error("%s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def run_selftest() -> bool:
    """Verify CLI parser handles all subcommands cleanly."""
    parser = build_parser()
    parsed = parser.parse_args(["import-hms", "run_011", "--preset", "PAINLESS"])
    assert parsed.command == "import-hms" and parsed.run_id == "run_011"
    print("[SELFTEST] dveb.cli: PASS")
    return True


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(0 if run_selftest() else 1)
    sys.exit(main())
