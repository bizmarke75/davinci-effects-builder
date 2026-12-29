"""Zero-dependency local HTTP API and Web Studio UI server for DaVinci Effects Builder.

Purpose:
    Serve the browser-based 337 West FX Studio UI (`web/index.html`) and expose
    local REST endpoints for inspecting HMS runs, importing hooks, editing per-shot
    FX stacks, auditing BIZMARKE brand compliance, compiling `.drfx`/`.otio` bundles,
    running local FFmpeg mastering, and opening folders within allowed workspace roots.

Inputs / Outputs:
    - HTTP GET/POST requests with JSON bodies on `127.0.0.1:<port>`.
    - Persists changes atomically via `ConfigStore` and `atomic_io`; returns JSON responses.

Dependencies:
    Python 3.10+ standard library plus `dveb.*` modules.

CLI Usage:
    python -m dveb.web_studio --selftest
    python -m dveb ui [--port 8765] [--no-browser]
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from dveb.atomic_io import read_json, write_json_atomic
from dveb.brand_assets import (
    audit_brand_compliance,
    default_brand_config,
    discover_brand_assets,
    ensure_brand_assets_dir,
)
from dveb.config import (
    ConfigStore,
    drive_relative_pipeline_root,
    sanitize_slug,
    win_to_colab_path,
)
from dveb.drfx_packager import build_master_library_drfx
from dveb.fx_presets import list_presets_metadata
from dveb.hms_bridge import (
    EXPORT_EXTENSIONS,
    import_hms_run_to_hook,
    list_hms_runs,
    list_pipeline_hooks,
    resolve_hook_json_path,
)
from dveb.master_finisher import finish_hook_master
from dveb.otio_enricher import build_hook_bundle

logger = logging.getLogger(__name__)


# === 1. STATIC ASSET & OS EXPLORER HELPERS ===


def _web_root_dir() -> Path:
    """Return the `web/` static asset directory sibling to the `dveb/` package."""
    return Path(__file__).resolve().parent.parent / "web"


def _open_in_file_manager(target: Path) -> None:
    """Open a validated local directory in Windows Explorer, Finder, or xdg-open."""
    if not target.exists():
        raise FileNotFoundError(f"Path does not exist: {target}")
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def _enrich_hook_for_ui(spec: dict[str, Any], pipeline_root: str | Path | None = None) -> dict[str, Any]:
    """Attach computed `_live` status/export/brand-audit metadata without mutating `hook.json`."""
    paths = spec.get("paths") or {}
    export_dir = Path(paths.get("export_dir") or "")
    masters_dir = Path(paths.get("masters_dir") or "")

    exports = (
        sorted(
            [
                {"name": p.name, "path": str(p), "bytes": p.stat().st_size}
                for p in export_dir.iterdir()
                if p.is_file() and p.suffix.lower() in EXPORT_EXTENSIONS
            ],
            key=lambda x: x["name"],
            reverse=True,
        )
        if export_dir.is_dir()
        else []
    )
    masters = (
        sorted(
            [
                {"name": p.name, "path": str(p), "bytes": p.stat().st_size}
                for p in masters_dir.iterdir()
                if p.is_file()
            ],
            key=lambda x: x["name"],
        )
        if masters_dir.is_dir()
        else []
    )
    out = dict(spec)
    out["brand"] = {**default_brand_config(), **(spec.get("brand") or {})}
    # `_live` is stripped before saving hook.json so volatile filesystem state never pollutes disk specs.
    out["_live"] = {
        "exports": exports,
        "masters": masters,
        "drfx_exists": Path(paths.get("drfx_path") or "").is_file(),
        "otio_exists": Path(paths.get("otio_path") or "").is_file(),
        "run_sheet_exists": Path(paths.get("run_sheet_path") or "").is_file(),
        "colab_hook_dir": win_to_colab_path(paths.get("hook_dir") or ""),
        "brand_audit": audit_brand_compliance(out, pipeline_root=pipeline_root),
    }
    return out


# === 2. HTTP SERVER & REST REQUEST HANDLER ===


class StudioServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared ConfigStore."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], config_store: ConfigStore) -> None:
        super().__init__(server_address, StudioRequestHandler)
        self.config_store = config_store


class StudioRequestHandler(BaseHTTPRequestHandler):
    """REST JSON API + static UI handler for DaVinci Effects Builder."""

    server: StudioServer

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("HTTP %s - %s", self.address_string(), fmt % args)

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Disable browser caching so edits to web/index.html or hook.json show immediately on refresh.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_path: Path) -> None:
        if not html_path.is_file():
            self._send_json({"error": f"UI asset missing: {html_path}"}, HTTPStatus.NOT_FOUND)
            return
        body = html_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Disable browser caching so edits to web/index.html or hook.json show immediately on refresh.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object.")
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                self._send_html(_web_root_dir() / "index.html")
                return

            if path == "/api/state":
                cfg = self.server.config_store.load()
                if Path(cfg.pipeline_root).is_dir():
                    ensure_brand_assets_dir(cfg.pipeline_root, create=True)
                self._send_json(
                    {
                        "config": cfg.to_dict(),
                        "colab_pipeline_root": win_to_colab_path(cfg.pipeline_root),
                        "colab_drive_relative": drive_relative_pipeline_root(cfg.pipeline_root),
                        "brand_assets": discover_brand_assets(cfg.pipeline_root),
                        "presets": list_presets_metadata(),
                        "hms_runs": list_hms_runs(cfg.hms_root),
                        "hooks": list_pipeline_hooks(cfg.pipeline_root),
                    }
                )
                return

            if path == "/api/presets":
                self._send_json(list_presets_metadata())
                return

            if path.startswith("/api/hooks/"):
                slug = urllib.parse.unquote(path[len("/api/hooks/") :]).strip("/")
                if not slug or "/" in slug:
                    self._send_json({"error": "Invalid hook slug"}, HTTPStatus.BAD_REQUEST)
                    return
                cfg = self.server.config_store.load()
                hpath = resolve_hook_json_path(slug, cfg.pipeline_root)
                spec = read_json(hpath)
                self._send_json({"hook": _enrich_hook_for_ui(spec, pipeline_root=cfg.pipeline_root)})
                return

            self._send_json({"error": f"Unknown endpoint: {path}"}, HTTPStatus.NOT_FOUND)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            logger.exception("GET %s failed", path)
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
            cfg = self.server.config_store.load()

            if path == "/api/config":
                updated = self.server.config_store.save(body)
                self._send_json(
                    {
                        "ok": True,
                        "config": updated.to_dict(),
                        "colab_drive_relative": drive_relative_pipeline_root(updated.pipeline_root),
                    }
                )
                return

            if path == "/api/import-hms":
                run_id = str(body.get("run_id") or "latest")
                preset = str(body.get("preset") or "PAINLESS")
                slug_override = body.get("slug") or None
                probe = bool(body.get("probe", True))
                spec = import_hms_run_to_hook(
                    hms_root=cfg.hms_root,
                    run_id=run_id,
                    pipeline_root=cfg.pipeline_root,
                    preset=preset,
                    slug_override=slug_override,
                    probe_media_files=probe,
                    create_dirs=True,
                )
                self._send_json({"ok": True, "hook": _enrich_hook_for_ui(spec, pipeline_root=cfg.pipeline_root)})
                return

            if path == "/api/build-master-pack":
                pack_name = sanitize_slug(str(body.get("pack_name") or "337West_Master_FX"))
                out_drfx = Path(cfg.pipeline_root) / "Master_FX_Library" / f"{pack_name}_Library.drfx"
                mirror = out_drfx.parent / f"{pack_name}_Source"
                res = build_master_library_drfx(out_drfx, pack_name=pack_name, mirror_src_dir=mirror)
                self._send_json({"ok": True, "result": res})
                return

            if path == "/api/open-path":
                raw_path = str(body.get("path") or "").strip()
                if not raw_path:
                    raise ValueError("Missing path")
                target = Path(raw_path).expanduser().resolve()
                # Security boundary: restrict Explorer launches strictly to configured workspace roots
                # so untrusted HTTP payloads cannot open arbitrary OS locations.
                allowed_roots = [
                    Path(cfg.pipeline_root).expanduser().resolve(),
                    Path(cfg.hms_root).expanduser().resolve(),
                    Path(cfg.local_videos_dir).expanduser().resolve(),
                ]
                if not any(target == r or r in target.parents for r in allowed_roots):
                    raise PermissionError(f"Path outside configured workspace roots: {target}")
                target.mkdir(parents=True, exist_ok=True)
                _open_in_file_manager(target)
                logger.info("Opened workspace folder via UI: %s", target)
                self._send_json({"ok": True, "opened": str(target)})
                return

            # Hook-scoped endpoints: /api/hooks/<slug>/(save|build|finish)
            if path.startswith("/api/hooks/"):
                parts = [urllib.parse.unquote(p) for p in path[len("/api/hooks/") :].strip("/").split("/")]
                if len(parts) != 2:
                    self._send_json({"error": "Invalid hook action URL"}, HTTPStatus.BAD_REQUEST)
                    return
                slug, action = parts
                hpath = resolve_hook_json_path(slug, cfg.pipeline_root)

                if action == "save":
                    hook_payload = body.get("hook") or body
                    if not isinstance(hook_payload, dict) or "shots" not in hook_payload:
                        raise ValueError("Invalid hook payload")
                    hook_payload.pop("_live", None)
                    hook_payload["updated_at"] = datetime.now(timezone.utc).isoformat()
                    write_json_atomic(hpath, hook_payload)
                    self._send_json({"ok": True, "hook": _enrich_hook_for_ui(hook_payload, pipeline_root=cfg.pipeline_root)})
                    return

                if action == "build":
                    if isinstance(body.get("hook"), dict):
                        hook_payload = dict(body["hook"])
                        hook_payload.pop("_live", None)
                        hook_payload["updated_at"] = datetime.now(timezone.utc).isoformat()
                        write_json_atomic(hpath, hook_payload)
                    result = build_hook_bundle(hpath)
                    updated_spec = read_json(hpath)
                    self._send_json({"ok": True, "result": result, "hook": _enrich_hook_for_ui(updated_spec, pipeline_root=cfg.pipeline_root)})
                    return

                if action == "finish":
                    report = finish_hook_master(
                        hook_json_path=hpath,
                        input_export=body.get("input_export") or None,
                        make_shorts=bool(body.get("make_shorts", False)),
                        make_square=bool(body.get("make_square", False)),
                        shorts_mode=body.get("shorts_mode") or "bizmarke_branded",
                        copy_to_videos=body.get("copy_to_videos"),
                        videos_dir=cfg.local_videos_dir,
                        encoder=str(body.get("encoder") or "libx264"),
                        crf_override=int(body["crf"]) if body.get("crf") is not None else None,
                        apply_watermark=body.get("apply_watermark"),
                        audio_codec=body.get("audio_codec") or None,
                    )
                    updated_spec = read_json(hpath)
                    self._send_json({"ok": True, "report": report, "hook": _enrich_hook_for_ui(updated_spec, pipeline_root=cfg.pipeline_root)})
                    return

            self._send_json({"error": f"Unknown endpoint: {path}"}, HTTPStatus.NOT_FOUND)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.FORBIDDEN)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            logger.exception("POST %s failed", path)
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)


# === 3. SERVER ENTRYPOINT ===


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    config_store: ConfigStore | None = None,
) -> None:
    """Start the local Web Studio HTTP server and block until Ctrl+C."""
    store = config_store or ConfigStore()
    httpd = StudioServer((host, int(port)), store)
    url = f"http://{host}:{httpd.server_port}"
    print(f"[dveb] 337 West DaVinci Effects Builder Web Studio running at {url}")
    print("[dveb] Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[dveb] Shutting down Web Studio.")
    finally:
        httpd.server_close()


# === 4. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Boot StudioServer on an ephemeral port and test state, HMS import, and bundle build APIs."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hms = root / "hms"
            run_dir = hms / "rollback" / "run_001"
            renders = root / "renders"
            run_dir.mkdir(parents=True)
            renders.mkdir(parents=True)

            (renders / "shot1.mp4").write_bytes(b"fake")
            (renders / "webtest_thebeats.txt").write_text("0.50\n2.00\n4.00\n", encoding="utf-8")
            (renders / "webtest_hooktimestamp.txt").write_text("10.0\n20.0\n10.0\n", encoding="utf-8")
            write_json_atomic(hms / "rollback" / "manifest_index.json", {"schema_version": 1, "runs": ["run_001"]})
            write_json_atomic(
                run_dir / "manifest.json",
                {
                    "schema_version": 1,
                    "run_id": "run_001",
                    "status": "completed",
                    "slug": "webtest_hook",
                    "renders_dir": str(renders),
                    "output_dir": str(renders),
                    "wav": "webtest_master_trimmed.wav",
                    "beats": "webtest_thebeats.txt",
                    "hooktimestamp": "webtest_hooktimestamp.txt",
                    "marker_count": 3,
                    "rename_map": [{"original": "a.mp4", "new": "shot1.mp4"}],
                },
            )

            store = ConfigStore(config_path=root / "cfg.json")
            store.save({"hms_root": str(hms), "pipeline_root": str(root / "Pipeline")})

            httpd = StudioServer(("127.0.0.1", 0), store)
            port = httpd.server_port
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # Bypass system HTTP proxies explicitly so loopback requests succeed inside sandboxes/VPNs.
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                base = f"http://127.0.0.1:{port}"
                with opener.open(f"{base}/api/state", timeout=5) as resp:
                    state = json.loads(resp.read().decode("utf-8"))
                    assert len(state["hms_runs"]) == 1

                req_imp = urllib.request.Request(
                    f"{base}/api/import-hms",
                    data=json.dumps({"run_id": "run_001", "preset": "PAINLESS", "probe": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_imp, timeout=5) as resp:
                    imp = json.loads(resp.read().decode("utf-8"))
                    assert imp["ok"] is True and imp["hook"]["slug"] == "webtest_hook"

                req_bld = urllib.request.Request(
                    f"{base}/api/hooks/webtest_hook/build",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_bld, timeout=5) as resp:
                    bld = json.loads(resp.read().decode("utf-8"))
                    assert bld["ok"] is True and bld["result"]["drfx"]["file_count"] == 2
            finally:
                httpd.shutdown()
                httpd.server_close()
                t.join(timeout=3)

        print("[SELFTEST] dveb.web_studio: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.web_studio selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.web_studio: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="dveb local Web Studio server")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
