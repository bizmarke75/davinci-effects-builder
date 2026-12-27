"""Atomic, zero-byte-protected file I/O utilities for DaVinci Effects Builder.

Purpose:
    Prevent partial, truncated, or 0-byte writes when saving `.json`, `.setting`,
    `.otio`, `.drfx`, `.wav`, `.md`, or `.mp4` artifacts across local disks and
    Google Drive for Desktop (`G:\\`).

Inputs / Outputs:
    - Text, bytes, JSON objects, or externally rendered sibling temp files.
    - Returns committed `pathlib.Path` targets; raises explicit OS/value errors on failure.

Dependencies:
    Python 3.10+ standard library only (`json`, `logging`, `os`, `tempfile`, `pathlib`).

CLI Usage:
    python -m dveb.atomic_io --selftest
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# === 1. ATOMIC WRITE PRIMITIVES ===


def write_text_atomic(
    path: str | Path,
    content: str,
    encoding: str = "utf-8",
    allow_empty: bool = False,
) -> Path:
    """Atomically write UTF-8 text via sibling temp file, fsync, size check, and replace.

    Raises:
        OSError: If the temp write produces 0 bytes while `allow_empty=False` or replace fails.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        # Place the temp file in target.parent so os.replace() stays on the same filesystem
        # and commits atomically (cross-drive temp files fail on Windows with WinError 17).
        # Force LF newlines so Resolve Lua .setting and OTIO exports stay cross-platform clean.
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline="\n",
            dir=target.parent,
            delete=False,
            suffix=".tmp",
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
            # Flush Python's buffer and fsync OS page cache before renaming so power/sync drops
            # on Google Drive for Desktop never expose an empty or half-written target.
            handle.flush()
            os.fsync(handle.fileno())
        size = temp_path.stat().st_size
        # Block accidental 0-byte truncation unless the caller explicitly allows empty output.
        if not allow_empty and size <= 0:
            raise OSError(f"Atomic text write produced a 0-byte file: {target}")
        os.replace(temp_path, target)
        logger.debug("Committed atomic text file: %s (%d bytes)", target, size)
    except Exception:
        # Clean up any leftover sibling .tmp file so failed writes never clutter project folders.
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
            logger.warning("Cleaned up failed temp file for %s: %s", target, temp_path)
        raise
    return target


def write_bytes_atomic(
    path: str | Path,
    data: bytes,
    allow_empty: bool = False,
) -> Path:
    """Atomically write binary bytes via sibling temp file, fsync, size check, and replace.

    Raises:
        OSError: If the temp write produces 0 bytes while `allow_empty=False` or replace fails.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        # Use target.parent so the final os.replace() is guaranteed atomic on the same volume.
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            delete=False,
            suffix=".tmp",
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        size = temp_path.stat().st_size
        if not allow_empty and size <= 0:
            raise OSError(f"Atomic byte write produced a 0-byte file: {target}")
        os.replace(temp_path, target)
        logger.debug("Committed atomic binary file: %s (%d bytes)", target, size)
    except Exception:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
            logger.warning("Cleaned up failed temp file for %s: %s", target, temp_path)
        raise
    return target


# === 2. JSON & EXTERNAL TEMP COMMIT ===


def write_json_atomic(path: str | Path, data: Any) -> Path:
    """Serialize data as formatted UTF-8 JSON (preserving Unicode) and commit atomically."""
    # ensure_ascii=False keeps em-dashes and international titles readable inside hook.json/OTIO.
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return write_text_atomic(path, serialized, encoding="utf-8", allow_empty=False)


def read_json(path: str | Path) -> Any:
    """Read and parse a UTF-8 JSON file, validating existence and non-zero size.

    Raises:
        FileNotFoundError: If `path` does not exist.
        ValueError: If `path` exists but is empty (0 bytes).
        json.JSONDecodeError: If file contents are not valid JSON.
    """
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"JSON file not found: {target}")
    # Fail loudly on 0-byte files so callers surface corruption immediately instead of a cryptic decode error.
    if target.stat().st_size <= 0:
        raise ValueError(f"JSON file is empty (0 bytes): {target}")
    logger.debug("Reading JSON file: %s (%d bytes)", target, target.stat().st_size)
    return json.loads(target.read_text(encoding="utf-8"))


def commit_temp_file(temp_path: str | Path, target_path: str | Path, min_bytes: int = 1) -> Path:
    """Validate an externally written temp file (e.g., FFmpeg/ZIP output) and replace target.

    Raises:
        FileNotFoundError: If `temp_path` does not exist.
        OSError: If `temp_path` is smaller than `min_bytes`.
    """
    src = Path(temp_path)
    dst = Path(target_path)
    if not src.is_file():
        raise FileNotFoundError(f"Temporary output file missing: {src}")
    size = src.stat().st_size
    # Delete undersized temp artifacts before raising so broken FFmpeg/ZIP outputs are never kept.
    if size < min_bytes:
        src.unlink(missing_ok=True)
        logger.warning("Rejected undersized temp output %s (%d < %d bytes)", src, size, min_bytes)
        raise OSError(f"Output file too small ({size} bytes < {min_bytes}): {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
    logger.debug("Committed external temp file: %s (%d bytes)", dst, size)
    return dst


# === 3. SELFTEST & CLI ===


def run_selftest() -> bool:
    """Run isolated self-tests for atomic_io."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            txt = root / "nested" / "hello.txt"
            write_text_atomic(txt, "hello world\n")
            assert txt.read_text(encoding="utf-8") == "hello world\n"

            try:
                write_text_atomic(root / "empty.txt", "")
                raise AssertionError("Expected 0-byte write to raise OSError")
            except OSError:
                assert not (root / "empty.txt").exists()

            raw = root / "blob.bin"
            write_bytes_atomic(raw, b"\x00\x01\x02")
            assert raw.read_bytes() == b"\x00\x01\x02"

            js = root / "sample.json"
            write_json_atomic(js, {"ok": True, "count": 3})
            loaded = read_json(js)
            assert loaded == {"ok": True, "count": 3}

            tmp_out = root / "render.tmp.mp4"
            tmp_out.write_bytes(b"12345")
            final_out = commit_temp_file(tmp_out, root / "final.mp4", min_bytes=4)
            assert final_out.read_bytes() == b"12345"
            assert not tmp_out.exists()

        print("[SELFTEST] dveb.atomic_io: PASS")
        return True
    except Exception as exc:
        logger.exception("dveb.atomic_io selftest failed: %s", exc)
        print(f"[SELFTEST] dveb.atomic_io: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="dveb atomic I/O utilities")
    parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
