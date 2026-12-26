"""Atomic forward-slash `.drfx` packager for DaVinci Resolve Free."""

from __future__ import annotations

import logging
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from dveb.atomic_io import commit_temp_file, write_text_atomic
from dveb.fx_compiler import compile_hook_macros, compile_master_library_macros, validate_setting_lua

logger = logging.getLogger(__name__)


def package_files_to_drfx(
    files_map: dict[str, str],
    out_drfx: str | Path,
    mirror_src_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Write compiled `.setting` files into a verified, forward-slash `.drfx` ZIP archive."""
    if not files_map:
        raise ValueError("Cannot build an empty .drfx package.")

    target = Path(out_drfx)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_drfx = target.with_name(f".{target.stem}.tmp.drfx")

    entries: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(tmp_drfx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for raw_rel, content in sorted(files_map.items()):
                rel_posix = raw_rel.replace("\\", "/").lstrip("/")
                if not rel_posix.startswith("Edit/"):
                    raise ValueError(f"Archive path must start with 'Edit/': {rel_posix}")
                issues = validate_setting_lua(content)
                if issues:
                    raise ValueError(f"Invalid .setting content for {rel_posix}: {'; '.join(issues)}")

                data = content.encode("utf-8")
                zf.writestr(rel_posix, data)
                entries.append({"archive_path": rel_posix, "bytes": len(data)})

                if mirror_src_dir is not None:
                    mirror_file = Path(mirror_src_dir) / Path(*rel_posix.split("/"))
                    write_text_atomic(mirror_file, content)

        # Verify archive integrity and POSIX slash compliance before atomic commit
        with zipfile.ZipFile(tmp_drfx, "r") as zcheck:
            bad = zcheck.testzip()
            if bad is not None:
                raise OSError(f"Corrupt ZIP entry in .drfx: {bad}")
            for name in zcheck.namelist():
                if "\\" in name:
                    raise ValueError(f"Windows backslash detected inside .drfx entry: {name}")

        commit_temp_file(tmp_drfx, target, min_bytes=64)
    except Exception:
        tmp_drfx.unlink(missing_ok=True)
        raise

    return {
        "drfx_path": str(target),
        "bytes": target.stat().st_size,
        "file_count": len(entries),
        "entries": entries,
        "mirror_src_dir": str(mirror_src_dir) if mirror_src_dir else None,
    }


def package_directory_to_drfx(src_dir: str | Path, out_drfx: str | Path) -> dict[str, Any]:
    """Package an existing `Edit/...` directory tree into a verified `.drfx` bundle."""
    root = Path(src_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Source FX folder not found: {root}")
    files_map: dict[str, str] = {}
    for fp in sorted(root.rglob("*.setting")):
        rel = fp.relative_to(root).as_posix()
        files_map[rel] = fp.read_text(encoding="utf-8")
    return package_files_to_drfx(files_map, out_drfx, mirror_src_dir=None)


def build_hook_drfx(hook_spec: dict[str, Any]) -> dict[str, Any]:
    """Compile and package a per-hook `.drfx` bundle + unpacked `FX_Pack_Source/` mirror."""
    files_map = compile_hook_macros(hook_spec)
    paths = hook_spec.get("paths") or {}
    out_drfx = Path(paths["drfx_path"])
    mirror_dir = Path(paths["bundle_dir"]) / "FX_Pack_Source"
    return package_files_to_drfx(files_map, out_drfx, mirror_src_dir=mirror_dir)


def build_master_library_drfx(
    out_drfx: str | Path,
    pack_name: str = "337West_Master_FX",
    mirror_src_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compile and package the one-time reusable 337 West Master FX Library `.drfx`."""
    files_map = compile_master_library_macros(pack_name=pack_name)
    return package_files_to_drfx(files_map, out_drfx, mirror_src_dir=mirror_src_dir)


def run_selftest() -> bool:
    """Run isolated self-tests for forward-slash `.drfx` packaging and ZIP integrity."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "Master.drfx"
            mirror = root / "src"
            res = build_master_library_drfx(out, mirror_src_dir=mirror)
            assert out.is_file() and res["file_count"] == 9
            with zipfile.ZipFile(out, "r") as zf:
                names = zf.namelist()
                assert len(names) == 9
                assert all("/" in n and "\\" not in n for n in names)
                assert any(n.startswith("Edit/Titles/") for n in names)
                assert any(n.startswith("Edit/Effects/") for n in names)

            repacked = root / "Repacked.drfx"
            res2 = package_directory_to_drfx(mirror, repacked)
            assert repacked.is_file() and res2["file_count"] == 9

        print("[SELFTEST] dveb.drfx_packager: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.drfx_packager selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.drfx_packager: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb .drfx bundle packager")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
