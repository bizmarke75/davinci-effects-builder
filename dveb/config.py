"""Persistent configuration and Google Drive / Colab path helpers for `dveb`.

Purpose:
    Centralize workspace path defaults (`hms_root`, `pipeline_root`, `local_videos_dir`),
    slug and Fusion Lua identifier sanitization, Windows-to-Colab Google Drive path
    translation, canonical hook directory creation, and atomic JSON config persistence.

Inputs / Outputs:
    - Reads/writes `%LOCALAPPDATA%\\DaVinciEffectsBuilder\\config.json` (or `DVEB_CONFIG_PATH`).
    - Translates paths like `G:\\My Drive\\...` -> `/content/drive/MyDrive/...`.

Dependencies:
    Python 3.10+ standard library plus `dveb.atomic_io`.

CLI Usage:
    python -m dveb.config --selftest
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from dveb.atomic_io import read_json, write_json_atomic

logger = logging.getLogger(__name__)


# === 1. DEFAULTS & CONFIG MODEL ===

DEFAULT_HMS_ROOT = Path(r"C:\github\projects\hook-management-system-main")
DEFAULT_PIPELINE_ROOT = Path(r"G:\My Drive\DaVinci_Hook_Pipeline")
DEFAULT_VIDEOS_DIR = Path.home() / "Videos"


@dataclass
class DvebConfig:
    """User-configurable paths and defaults for DaVinci Effects Builder."""

    hms_root: str = str(DEFAULT_HMS_ROOT)
    pipeline_root: str = str(DEFAULT_PIPELINE_ROOT)
    local_videos_dir: str = str(DEFAULT_VIDEOS_DIR)
    default_fps: float = 24.0
    default_resolution: str = "1280x720"
    web_host: str = "127.0.0.1"
    web_port: int = 8765

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to a plain JSON-safe dictionary."""
        return asdict(self)

    @property
    def hms_root_path(self) -> Path:
        return Path(self.hms_root).expanduser()

    @property
    def pipeline_root_path(self) -> Path:
        return Path(self.pipeline_root).expanduser()

    @property
    def local_videos_path(self) -> Path:
        return Path(self.local_videos_dir).expanduser()


def default_config_path() -> Path:
    """Return the persisted config file path under LOCALAPPDATA (or env override)."""
    # Allow isolated test/CI runs to redirect config storage without touching user AppData.
    override = os.environ.get("DVEB_CONFIG_PATH")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "DaVinciEffectsBuilder" / "config.json"


# === 2. PATH & IDENTIFIER SANITIZERS ===


def sanitize_slug(raw: str) -> str:
    """Normalize an arbitrary track or project name into a filesystem-safe slug."""
    # Replace runs of non-alphanumeric characters (excluding _ and -) with single underscores
    # so slugs remain safe in Windows folder names, .drfx filenames, and OTIO URLs.
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (raw or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_-")
    return cleaned or "untitled_hook"


def sanitize_lua_identifier(raw: str, prefix: str = "FX_") -> str:
    """Convert a string into a safe Fusion Lua operator identifier."""
    # Lua table keys/operator names allow only [A-Za-z0-9_] and cannot start with a digit.
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", (raw or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "Macro"
    if cleaned[0].isdigit():
        cleaned = f"{prefix}{cleaned}"
    return cleaned


def win_to_colab_path(path_str: str | Path) -> str:
    """Translate a Google Drive for Desktop Windows path (e.g. G:\\My Drive\\...) to Colab path."""
    raw = str(path_str).replace("\\", "/")
    # Match any Windows Drive letter (G:, H:, etc.) mounted to "My Drive/..." so Colab notebooks
    # receive the standard Linux mount path regardless of the user's chosen drive letter.
    match = re.match(r"^[A-Za-z]:/My Drive/(.*)$", raw, flags=re.IGNORECASE)
    if match:
        return "/content/drive/MyDrive/" + match.group(1).lstrip("/")
    match_root = re.match(r"^[A-Za-z]:/My Drive/?$", raw, flags=re.IGNORECASE)
    if match_root:
        return "/content/drive/MyDrive"
    return raw


def drive_relative_pipeline_root(pipeline_root: str | Path) -> str:
    """Extract the path relative to MyDrive for Colab configuration snippets."""
    colab = win_to_colab_path(pipeline_root)
    prefix = "/content/drive/MyDrive/"
    if colab.startswith(prefix):
        return colab[len(prefix) :].strip("/")
    return "DaVinci_Hook_Pipeline"


def ensure_hook_dirs(
    pipeline_root: str | Path,
    slug: str,
    create: bool = True,
) -> dict[str, Path]:
    """Return canonical Hook Pipeline folder paths under `<pipeline_root>/Hooks/<slug>/`."""
    safe_slug = sanitize_slug(slug)
    hook_dir = Path(pipeline_root).expanduser() / "Hooks" / safe_slug
    dirs = {
        "hook_dir": hook_dir,
        "source_dir": hook_dir / "01_source",
        "bundle_dir": hook_dir / "02_resolve_bundle",
        "export_dir": hook_dir / "03_resolve_export",
        "masters_dir": hook_dir / "04_masters",
        "hook_json": hook_dir / "hook.json",
    }
    if create:
        for key in ("hook_dir", "source_dir", "bundle_dir", "export_dir", "masters_dir"):
            dirs[key].mkdir(parents=True, exist_ok=True)
        logger.debug("Ensured canonical hook folders for '%s' under %s", safe_slug, hook_dir)
    return dirs


# === 3. PERSISTENT CONFIG STORE ===


class ConfigStore:
    """Atomically load, merge, and persist DvebConfig settings."""

    def __init__(self, config_path: str | Path | None = None) -> None:
        self.config_path = (
            Path(config_path).expanduser().resolve()
            if config_path is not None
            else default_config_path()
        )

    def load(self) -> DvebConfig:
        """Load persisted config with environment-variable overrides applied."""
        cfg = DvebConfig()
        if self.config_path.is_file():
            try:
                raw = read_json(self.config_path)
                if isinstance(raw, dict):
                    cfg = self._apply_dict(cfg, raw)
            except Exception as exc:
                # Fall back to defaults rather than crashing CLI/UI startup on unreadable config.
                logger.warning("Ignoring invalid config at %s: %s", self.config_path, exc)

        # Environment overrides win last so batch scripts and tests can temporarily retarget paths.
        if os.environ.get("DVEB_HMS_ROOT"):
            cfg.hms_root = os.environ["DVEB_HMS_ROOT"]
        if os.environ.get("DVEB_PIPELINE_ROOT"):
            cfg.pipeline_root = os.environ["DVEB_PIPELINE_ROOT"]
        if os.environ.get("DVEB_VIDEOS_DIR"):
            cfg.local_videos_dir = os.environ["DVEB_VIDEOS_DIR"]
        return cfg

    def save(self, updates: dict[str, Any]) -> DvebConfig:
        """Merge updates into persisted config and write atomically."""
        cfg = self._apply_dict(self.load(), updates)
        write_json_atomic(self.config_path, cfg.to_dict())
        logger.debug("Saved dveb config to %s (pipeline_root=%s, port=%d)", self.config_path, cfg.pipeline_root, cfg.web_port)
        return cfg

    @staticmethod
    def _apply_dict(cfg: DvebConfig, data: dict[str, Any]) -> DvebConfig:
        """Validate and merge raw JSON keys onto a DvebConfig instance."""
        if isinstance(data.get("hms_root"), str) and data["hms_root"].strip():
            cfg.hms_root = data["hms_root"].strip()
        if isinstance(data.get("pipeline_root"), str) and data["pipeline_root"].strip():
            cfg.pipeline_root = data["pipeline_root"].strip()
        if isinstance(data.get("local_videos_dir"), str) and data["local_videos_dir"].strip():
            cfg.local_videos_dir = data["local_videos_dir"].strip()
        # Clamp FPS to sane video range (1..120) and ignore malformed values gracefully.
        if data.get("default_fps") is not None:
            try:
                fps = float(data["default_fps"])
                if 1.0 <= fps <= 120.0:
                    cfg.default_fps = fps
            except (TypeError, ValueError):
                logger.debug("Ignoring invalid default_fps value: %r", data.get("default_fps"))
        if isinstance(data.get("default_resolution"), str) and "x" in data["default_resolution"]:
            cfg.default_resolution = data["default_resolution"].strip()
        if isinstance(data.get("web_host"), str) and data["web_host"].strip():
            cfg.web_host = data["web_host"].strip()
        # Restrict ports to unprivileged user space (1024..65535).
        if data.get("web_port") is not None:
            try:
                port = int(data["web_port"])
                if 1024 <= port <= 65535:
                    cfg.web_port = port
            except (TypeError, ValueError):
                logger.debug("Ignoring invalid web_port value: %r", data.get("web_port"))
        return cfg


# === 4. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for config persistence and path translation."""
    try:
        assert sanitize_slug("Public Pretenders (Concept A)!") == "Public_Pretenders_Concept_A"
        assert sanitize_lua_identifier("01_Shot 1-Look") == "FX_01_Shot_1_Look"
        assert (
            win_to_colab_path(r"G:\My Drive\DaVinci_Hook_Pipeline\Hooks\demo")
            == "/content/drive/MyDrive/DaVinci_Hook_Pipeline/Hooks/demo"
        )
        assert (
            drive_relative_pipeline_root(r"G:\My Drive\DaVinci_Hook_Pipeline")
            == "DaVinci_Hook_Pipeline"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ConfigStore(config_path=root / "cfg" / "config.json")
            saved = store.save({"pipeline_root": str(root / "Pipeline"), "web_port": 9001})
            assert saved.web_port == 9001
            loaded = store.load()
            assert loaded.pipeline_root == str(root / "Pipeline")
            assert loaded.web_port == 9001

            dirs = ensure_hook_dirs(root / "Pipeline", "my hook!", create=True)
            assert dirs["bundle_dir"].is_dir()
            assert dirs["export_dir"].is_dir()
            assert dirs["masters_dir"].is_dir()
            assert dirs["hook_json"].parent == dirs["hook_dir"]

        print("[SELFTEST] dveb.config: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.config selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.config: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb config utilities")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
