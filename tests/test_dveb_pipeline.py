"""End-to-end unit and integration test suite for DaVinci Effects Builder (dveb)."""

from __future__ import annotations

import ast
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from dveb.atomic_io import read_json, write_json_atomic
from dveb.brand_assets import (
    EMBLEM_FILENAME,
    audit_brand_compliance,
    discover_brand_assets,
    ensure_brand_assets_dir,
)
from dveb.config import ConfigStore, drive_relative_pipeline_root, win_to_colab_path
from dveb.drfx_packager import build_master_library_drfx
from dveb.fx_compiler import (
    compile_effect_macro,
    compile_title_macro,
    validate_setting_lua,
)
from dveb.fx_presets import BRAND_PRESETS, FX_MODULE_CATALOG, get_preset_stack
from dveb.hms_bridge import import_hms_run_to_hook, list_hms_runs, list_pipeline_hooks
from dveb.master_finisher import finish_hook_master
from dveb.otio_enricher import build_hook_bundle
from dveb.web_studio import StudioServer


class TestDvebPipeline(unittest.TestCase):
    """Comprehensive tests covering HMS import, FX compilation, OTIO, Web API, Colab NB, and FFmpeg finish."""

    def test_colab_path_translation(self) -> None:
        self.assertEqual(
            win_to_colab_path(r"G:\My Drive\DaVinci_Hook_Pipeline\Hooks\public_pretenders"),
            "/content/drive/MyDrive/DaVinci_Hook_Pipeline/Hooks/public_pretenders",
        )
        self.assertEqual(
            drive_relative_pipeline_root(r"g:/my drive/DaVinci_Hook_Pipeline"),
            "DaVinci_Hook_Pipeline",
        )

    def test_all_presets_compile_with_zero_guardrail_violations(self) -> None:
        for preset_key in BRAND_PRESETS:
            stack = get_preset_stack(preset_key)
            lua = compile_effect_macro(
                macro_name=f"Preset_{preset_key}",
                fx_stack=stack,
                hit_frames=[36, 112, 198],
                total_frames=240,
            )
            issues = validate_setting_lua(lua)
            self.assertEqual(issues, [], f"Preset {preset_key} failed validation: {issues}")
            self.assertNotIn("ChannelBooleans", lua)
            self.assertNotIn("SubTree", lua)

    def test_softglow_gain_and_contrast_clamped(self) -> None:
        stack = {key: {**meta["defaults"], "enabled": True} for key, meta in FX_MODULE_CATALOG.items()}
        stack["halation"]["gain"] = 5.0
        stack["anamorphic_flare"]["gain"] = 4.5
        stack["film_grade"]["contrast"] = 1.2
        lua = compile_effect_macro("ClampTest", stack, hit_frames=[48], total_frames=240)
        self.assertEqual(validate_setting_lua(lua), [])
        self.assertIn("Contrast = Input { Value = 0.14, }", lua)
        self.assertNotIn("Gain = Input { Value = 5", lua)
        self.assertNotIn("Gain = Input { Value = 4.5", lua)

    def test_ambient_drift_uses_smooth_frame_frequencies(self) -> None:
        stack = {key: {**meta["defaults"], "enabled": False} for key, meta in FX_MODULE_CATALOG.items()}
        stack["film_grade"]["enabled"] = True
        stack["beat_shake"] = {**FX_MODULE_CATALOG["beat_shake"]["defaults"], "enabled": True, "ambient_drift": True}
        lua = compile_effect_macro("DriftTest", stack, hit_frames=[], total_frames=240)
        self.assertEqual(validate_setting_lua(lua), [])
        self.assertIn("sin(time*0.047)*0.0028", lua)
        self.assertIn("cos(time*0.057)*0.0022", lua)
        self.assertIn("sin(time*0.039)*0.18", lua)
        self.assertNotIn("sin(time*1.9)", lua)
        self.assertNotIn("cos(time*2.3)", lua)

    def test_title_card_escaping_and_frame0_safety(self) -> None:
        for style in ("black_signal", "documentary"):
            lua = compile_title_macro(
                macro_name=f"Title_{style}",
                title='THE "WOLVES" \\ LIE',
                subtitle="BIZMARKE — THE BLACK SIGNAL",
                style=style,
                accent_hex="#BC151D",
                duration_frames=96,
            )
            self.assertEqual(validate_setting_lua(lua), [])
            self.assertIn('Font = Input { Value = "Open Sans", }', lua)
            self.assertIn("UseFrameFormatSettings = Input { Value = 1, }", lua)
            self.assertIn('StyledText = Input { Value = "THE \\"WOLVES\\" \\\\ LIE", }', lua)

    def test_master_library_drfx_uses_forward_slashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_drfx = Path(tmp) / "337West_Master_FX_Library.drfx"
            res = build_master_library_drfx(out_drfx)
            self.assertTrue(out_drfx.is_file())
            self.assertEqual(res["file_count"], 9)
            with zipfile.ZipFile(out_drfx, "r") as zf:
                self.assertIsNone(zf.testzip())
                for entry in zf.namelist():
                    self.assertNotIn("\\", entry)
                    self.assertTrue(entry.startswith("Edit/"))

    def test_hms_import_beat_cut_otio_and_dialogue_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hms = root / "hms"
            run_dir = hms / "rollback" / "run_005"
            renders = root / "renders"
            run_dir.mkdir(parents=True)
            renders.mkdir(parents=True)

            for i in range(1, 4):
                (renders / f"shot{i}.mp4").write_bytes(b"vid")
            beats = [round(i * 0.5, 3) for i in range(1, 58)]
            (renders / "test_slug_thebeats.txt").write_text(
                "\n".join(str(b) for b in beats) + "\n", encoding="utf-8"
            )
            (renders / "test_slug_hooktimestamp.txt").write_text("50.0\n80.0\n30.0\n", encoding="utf-8")
            (renders / "test_slug_master_trimmed.wav").write_bytes(b"RIFFdemo")

            write_json_atomic(hms / "rollback" / "manifest_index.json", {"schema_version": 1, "runs": ["run_005"]})
            write_json_atomic(
                run_dir / "manifest.json",
                {
                    "schema_version": 1,
                    "run_id": "run_005",
                    "status": "completed",
                    "slug": "test_slug",
                    "renders_dir": str(renders),
                    "output_dir": str(renders),
                    "wav": "test_slug_master_trimmed.wav",
                    "beats": "test_slug_thebeats.txt",
                    "hooktimestamp": "test_slug_hooktimestamp.txt",
                    "marker_count": len(beats),
                    "rename_map": [
                        {"original": f"raw_{i}.mp4", "new": f"shot{i}.mp4"} for i in range(1, 4)
                    ],
                },
            )

            runs = list_hms_runs(hms)
            self.assertEqual(len(runs), 1)

            pipeline = root / "Pipeline"
            spec = import_hms_run_to_hook(
                hms_root=hms,
                run_id="latest",
                pipeline_root=pipeline,
                preset="PUBLIC_EXECUTION",
                probe_media_files=False,
                create_dirs=True,
            )
            # Enable dialogue keep on shot 1 and beat-cut slicing on shot 2
            spec["shots"][0]["keep_audio"] = True
            spec["shots"][1]["beat_cut"] = {"enabled": True, "every_n_beats": 1, "min_cut_frames": 6}
            hpath = Path(spec["paths"]["hook_json"])
            write_json_atomic(hpath, spec)

            bundle = build_hook_bundle(hpath)
            otio = read_json(bundle["otio"]["otio_path"])
            tracks = otio["tracks"]["children"]
            # V1 + A1 Dialogue + A2 Master WAV
            self.assertEqual(len(tracks), 3)
            self.assertEqual(tracks[1]["name"], "A1 - Kept Shot Dialogue")
            self.assertEqual(tracks[2]["name"], "A2 - Master Hook WAV")
            # Shot 2 beat-sliced produces multiple V1 clips (> 3 total)
            self.assertGreater(len(tracks[0]["children"]), 10)
            self.assertTrue(Path(bundle["drfx"]["drfx_path"]).is_file())
            self.assertTrue(Path(bundle["run_sheet"]).is_file())

            hooks = list_pipeline_hooks(pipeline)
            self.assertEqual(len(hooks), 1)
            self.assertEqual(hooks[0]["status"], "bundle_built")

    def test_web_studio_api_and_path_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hms = root / "hms"
            (hms / "rollback").mkdir(parents=True)
            write_json_atomic(hms / "rollback" / "manifest_index.json", {"schema_version": 1, "runs": []})

            store = ConfigStore(config_path=root / "cfg.json")
            store.save(
                {
                    "hms_root": str(hms),
                    "pipeline_root": str(root / "Pipeline"),
                    "local_videos_dir": str(root / "Videos"),
                }
            )
            httpd = StudioServer(("127.0.0.1", 0), store)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                base = f"http://127.0.0.1:{httpd.server_port}"
                # UI serves HTML
                with opener.open(f"{base}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn("DAVINCI EFFECTS BUILDER", html)

                # Master pack endpoint works
                req_mp = urllib.request.Request(
                    f"{base}/api/build-master-pack",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_mp, timeout=5) as resp:
                    mp = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(mp["ok"])
                    self.assertTrue(Path(mp["result"]["drfx_path"]).is_file())

                # Path traversal outside workspace roots must be rejected with 403
                req_bad = urllib.request.Request(
                    f"{base}/api/open-path",
                    data=json.dumps({"path": r"C:\Windows\System32"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_bad, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                t.join(timeout=3)

    def test_colab_notebook_structure_and_python_syntax(self) -> None:
        nb_path = Path(__file__).resolve().parent.parent / "colab" / "hook_master_worker.ipynb"
        self.assertTrue(nb_path.is_file())
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        self.assertEqual(nb.get("nbformat"), 4)
        code_cells = [c for c in nb.get("cells", []) if c.get("cell_type") == "code"]
        self.assertEqual(len(code_cells), 4)
        for idx, cell in enumerate(code_cells, start=1):
            # Replace shell bang lines (!pip, !nvidia-smi) with `pass` to AST-parse Python syntax cleanly
            src_lines = []
            for line in cell.get("source", []):
                stripped = line.lstrip()
                if stripped.startswith("!"):
                    indent = line[: len(line) - len(stripped)]
                    src_lines.append(f"{indent}pass\n")
                else:
                    src_lines.append(line)
            ast.parse("".join(src_lines), filename=f"colab_cell_{idx}.py")

    def test_local_master_finisher_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            export_dir = root / "03_resolve_export"
            masters_dir = root / "04_masters"
            export_dir.mkdir()
            masters_dir.mkdir()
            src = export_dir / "demo_export.mov"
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
                    str(src),
                ],
                check=True,
            )
            hook_json = root / "hook.json"
            write_json_atomic(
                hook_json,
                {
                    "slug": "unit_finish",
                    "paths": {"export_dir": str(export_dir), "masters_dir": str(masters_dir)},
                    "mastering": {"local_crf": 23, "local_preset": "ultrafast"},
                },
            )
            report = finish_hook_master(
                hook_json,
                make_shorts=True,
                make_square=False,
                shorts_mode="center_crop",
                copy_to_videos=False,
            )
            self.assertTrue(Path(report["outputs"]["master_1080p"]["path"]).is_file())
            self.assertTrue(Path(report["outputs"]["shorts_9x16"]["path"]).is_file())
            self.assertEqual(report["outputs"]["shorts_9x16"]["probe"]["width"], 1080)
            self.assertEqual(report["outputs"]["shorts_9x16"]["probe"]["height"], 1920)

    def test_brand_audit_otio_v2_sting_and_branded_9x16(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = root / "Pipeline"
            brand_dir = ensure_brand_assets_dir(pipeline, create=True)
            emblem = brand_dir / EMBLEM_FILENAME
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0xD6D0C5@0.95:s=160x160:d=1",
                    "-frames:v",
                    "1",
                    str(emblem),
                ],
                check=True,
            )
            discovered = discover_brand_assets(pipeline)
            self.assertTrue(discovered["has_emblem"])

            renders = root / "renders"
            renders.mkdir()
            (renders / "shot1.mp4").write_bytes(b"v1")
            wav = renders / "track.wav"
            wav.write_bytes(b"RIFFdemo")

            from dveb.hms_bridge import import_folder_to_hook

            spec = import_folder_to_hook(
                renders_dir=renders,
                wav_path=wav,
                slug="brand_demo",
                pipeline_root=pipeline,
                preset="PUBLIC_EXECUTION",
                probe_media_files=False,
                create_dirs=True,
            )
            # Trigger 10% crimson warning on PUBLIC_EXECUTION
            spec["shots"][0]["fx_stack"]["snare_flash"]["enabled"] = True
            spec["shots"][0]["fx_stack"]["snare_flash"]["color_hex"] = "#BC151D"
            audit = audit_brand_compliance(spec, pipeline_root=pipeline)
            self.assertFalse(audit["ok"])
            self.assertTrue(any("PUBLIC EXECUTION" in w for w in audit["warnings"]))

            # Restore bone-white flash -> clean pass + V2 Brand Emblem Sting in OTIO
            spec["shots"][0]["fx_stack"]["snare_flash"]["color_hex"] = "#D6D0C5"
            hpath = Path(spec["paths"]["hook_json"])
            write_json_atomic(hpath, spec)

            bundle = build_hook_bundle(hpath)
            self.assertTrue(bundle["brand_audit"]["ok"])
            self.assertTrue(bundle["otio"]["emblem_sting_added"])
            otio = read_json(bundle["otio"]["otio_path"])
            track_names = [t["name"] for t in otio["tracks"]["children"]]
            self.assertIn("V2 - Brand Emblem Sting", track_names)

            # Render real FFmpeg 1080p watermark + bizmarke_branded 9:16
            export_dir = Path(spec["paths"]["export_dir"])
            src = export_dir / "resolve_out.mov"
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
                    "sine=frequency=220:duration=1:sample_rate=48000",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(src),
                ],
                check=True,
            )
            spec["mastering"]["local_preset"] = "ultrafast"
            spec["mastering"]["local_crf"] = 23
            write_json_atomic(hpath, spec)

            fin = finish_hook_master(
                hpath,
                make_shorts=True,
                shorts_mode="bizmarke_branded",
                apply_watermark=True,
                copy_to_videos=False,
            )
            self.assertTrue(fin["outputs"]["master_1080p"]["watermark_applied"])
            self.assertTrue(fin["outputs"]["shorts_9x16"]["emblem_embedded"])
            self.assertEqual(fin["outputs"]["shorts_9x16"]["probe"]["width"], 1080)
            self.assertEqual(fin["outputs"]["shorts_9x16"]["probe"]["height"], 1920)

    def test_otio_native_smpte_dissolve_transitions_and_handles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            renders = root / "renders"
            renders.mkdir()
            (renders / "shot1.mp4").write_bytes(b"v1")
            (renders / "shot2.mp4").write_bytes(b"v2")
            wav = renders / "track.wav"
            wav.write_bytes(b"RIFFdemo")

            from dveb.hms_bridge import import_folder_to_hook

            spec = import_folder_to_hook(
                renders_dir=renders,
                wav_path=wav,
                slug="dissolve_test",
                pipeline_root=root / "Pipeline",
                preset="PAINLESS",
                probe_media_files=False,
                create_dirs=True,
            )
            # Shot 1: 192 avail, 186 timeline -> 6f tail handle; Shot 2: 96 avail -> needs 4f head handle auto-carved
            spec["shots"][0]["frames"] = 186
            spec["shots"][0]["source_frames"] = 192
            spec["shots"][1]["frames"] = 96
            spec["shots"][1]["source_frames"] = 96
            spec["shots"][1]["transition_in"] = {"type": "SMPTE_Dissolve", "frames": 8}
            hpath = Path(spec["paths"]["hook_json"])
            write_json_atomic(hpath, spec)

            bundle = build_hook_bundle(hpath)
            self.assertEqual(bundle["otio"]["transitions_added"], 1)
            otio = read_json(bundle["otio"]["otio_path"])
            v1_children = otio["tracks"]["children"][0]["children"]
            self.assertEqual([c["OTIO_SCHEMA"] for c in v1_children], ["Clip.2", "Transition.1", "Clip.2"])
            tr = v1_children[1]
            self.assertEqual(tr["transition_type"], "SMPTE_Dissolve")
            self.assertEqual(tr["in_offset"]["value"], 4.0)
            self.assertEqual(tr["out_offset"]["value"], 4.0)
            # Verify incoming clip has >= 4f head handle and does not exceed available duration
            c2 = v1_children[2]
            c2_start = c2["source_range"]["start_time"]["value"]
            c2_dur = c2["source_range"]["duration"]["value"]
            c2_avail = c2["media_references"]["DEFAULT_MEDIA"]["available_range"]["duration"]["value"]
            self.assertGreaterEqual(c2_start, 4.0)
            self.assertLessEqual(c2_start + c2_dur, c2_avail)

    def test_master_finisher_audio_codecs_and_no_double_aac(self) -> None:
        from dveb.master_finisher import _audio_codec_args, _probe_audio_codec_name

        # Verify clean AAC HQ flags and zero-re-encode stream copy args.
        self.assertEqual(_audio_codec_args("copy"), ["-c:a", "copy"])
        hq = _audio_codec_args("aac_hq", "320k")
        self.assertIn("384k", hq)
        self.assertIn("-aac_is", hq)
        self.assertIn("0", hq)
        self.assertIn("-aac_pns", hq)
        self.assertIn("-cutoff", hq)
        self.assertIn("20000", hq)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            export_dir = root / "03_resolve_export"
            masters_dir = root / "04_masters"
            export_dir.mkdir()
            masters_dir.mkdir()
            src = export_dir / "pcm_export.mov"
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
                    "pcm_s24le",
                    str(src),
                ],
                check=True,
            )
            hook_json = root / "hook.json"
            write_json_atomic(
                hook_json,
                {
                    "slug": "audio_test",
                    "paths": {"export_dir": str(export_dir), "masters_dir": str(masters_dir)},
                    "mastering": {"local_crf": 23, "local_preset": "ultrafast"},
                },
            )

            # 1. pcm_copy -> .mov keeps bit-exact pcm_s24le; Shorts encodes ONCE to aac_hq.
            rep_pcm = finish_hook_master(
                hook_json,
                audio_codec="pcm_copy",
                make_shorts=True,
                make_square=False,
                shorts_mode="center_crop",
                copy_to_videos=False,
            )
            m_pcm = Path(rep_pcm["outputs"]["master_1080p"]["path"])
            s_pcm = Path(rep_pcm["outputs"]["shorts_9x16"]["path"])
            self.assertEqual(m_pcm.suffix, ".mov")
            self.assertEqual(_probe_audio_codec_name(m_pcm), "pcm_s24le")
            self.assertEqual(s_pcm.suffix, ".mp4")
            self.assertEqual(_probe_audio_codec_name(s_pcm), "aac")

            # 2. flac -> .mp4 master uses lossless FLAC; Shorts stream-copies FLAC with zero re-encode.
            rep_flac = finish_hook_master(
                hook_json,
                audio_codec="flac",
                make_shorts=True,
                make_square=False,
                shorts_mode="center_crop",
                copy_to_videos=False,
            )
            m_flac = Path(rep_flac["outputs"]["master_1080p"]["path"])
            s_flac = Path(rep_flac["outputs"]["shorts_9x16"]["path"])
            self.assertEqual(m_flac.suffix, ".mp4")
            self.assertEqual(_probe_audio_codec_name(m_flac), "flac")
            self.assertEqual(s_flac.suffix, ".mp4")
            self.assertEqual(_probe_audio_codec_name(s_flac), "flac")


if __name__ == "__main__":
    unittest.main(verbosity=2)
