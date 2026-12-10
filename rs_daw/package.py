"""Build a clean, reproducible upload archive of the project (``python3 -m rs_daw package``).

The archive holds the project under one top-level folder and leaves out everything that is
generated or local: VCS metadata, Python/test/lint caches, build outputs, virtualenvs, the
Studio's local data (``studio_data/``: sessions, custom sounds, decoded-sample cache) and
``dist/`` itself. Before writing, it enforces the upload limits (default: no file over 10 MB,
archive at most 50 MB) and the hygiene rules (no compressed audio such as ``.mp3``/``.m4a``
shipped as loose files, no editor/agent artifacts). Entries are sorted and time-stamped
1980-01-01, so building twice gives byte-identical archives.
"""

from __future__ import annotations

import fnmatch
from pathlib import Path
import zipfile

__all__ = ["PackageError", "DEFAULT_MAX_FILE_MB", "DEFAULT_MAX_TOTAL_MB", "build_package", "collect_files"]

DEFAULT_MAX_FILE_MB = 10.0
DEFAULT_MAX_TOTAL_MB = 50.0
EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox", ".venv", "venv",
    "node_modules", "dist", "build", "studio_data", ".idea", ".vscode", "coverage", ".ipynb_checkpoints",
}  # fmt: skip
EXCLUDED_GLOBS = ("*.pyc", "*.pyo", "*.egg-info", ".DS_Store", "Thumbs.db", "*.swp", "*~", ".coverage", "*.sqlite", "*.db", "*.log")
FORBIDDEN_EXTS = {".mp3", ".m4a", ".aac", ".psarc", ".rdata", ".rhistory", ".rproj"}
FORBIDDEN_NAMES = {".rproj.user", "agents.md", "claude.md", ".agents"}
FIXED_DATE = (1980, 1, 1, 0, 0, 0)
MB = 1024 * 1024


class PackageError(ValueError):
    """The project violates an upload limit or hygiene rule (nothing was written)."""


def _excluded(rel: Path) -> bool:
    if any(part in EXCLUDED_DIRS for part in rel.parts[:-1]):
        return True
    name = rel.name
    return name in EXCLUDED_DIRS or any(fnmatch.fnmatch(name, pattern) for pattern in EXCLUDED_GLOBS)


def collect_files(project_root: str | Path) -> list[Path]:
    """Files that belong in the archive (relative paths, sorted)."""
    root = Path(project_root).resolve()
    files = []
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if _excluded(rel) or any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if path.is_symlink():
            raise PackageError(f"Symlinks are not allowed in the upload: {rel}")
        if path.is_file():
            files.append(rel)
    return sorted(files, key=lambda p: p.as_posix())


def _check(root: Path, files: list[Path], max_file_bytes: int) -> tuple[list[str], int]:
    problems = []
    total = 0
    for rel in files:
        lower = rel.name.lower()
        if lower in FORBIDDEN_NAMES or any(part.lower() in FORBIDDEN_NAMES for part in rel.parts):
            problems.append(f"forbidden artifact: {rel.as_posix()}")
        if rel.suffix.lower() in FORBIDDEN_EXTS:
            problems.append(f"forbidden file type {rel.suffix}: {rel.as_posix()}")
        size = (root / rel).stat().st_size
        total += size
        if size > max_file_bytes:
            problems.append(f"{rel.as_posix()} is {size / MB:.1f} MB (limit {max_file_bytes / MB:.0f} MB per file)")
    return problems, total


def build_package(
    project_root: str | Path,
    output: str | Path | None = None,
    max_file_mb: float = DEFAULT_MAX_FILE_MB,
    max_total_mb: float = DEFAULT_MAX_TOTAL_MB,
    top_folder: str | None = None,
) -> dict[str, object]:
    """Write ``output`` (default ``<root>/dist/<folder>.zip``) and return a report dict.

    Raises ``PackageError`` (and writes nothing) if a file is too large, the archive would exceed
    ``max_total_mb``, or a hygiene rule is broken.
    """
    root = Path(project_root).resolve()
    folder = top_folder or root.name
    out = Path(output) if output is not None else root / "dist" / f"{folder}.zip"
    files = collect_files(root)
    if not files:
        raise PackageError(f"No files to package under {root}")
    problems, total = _check(root, files, int(max_file_mb * MB))
    if problems:
        raise PackageError("Upload check failed: " + "; ".join(problems))
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in files:
            info = zipfile.ZipInfo(f"{folder}/{rel.as_posix()}", date_time=FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, (root / rel).read_bytes(), compresslevel=9)
    zip_bytes = tmp.stat().st_size
    if zip_bytes > max_total_mb * MB:
        tmp.unlink()
        raise PackageError(f"Archive would be {zip_bytes / MB:.1f} MB (limit {max_total_mb:.0f} MB)")
    tmp.replace(out)
    largest = max(files, key=lambda rel: (root / rel).stat().st_size)
    return {
        "output": str(out),
        "folder": folder,
        "files": len(files),
        "uncompressed_bytes": total,
        "zip_bytes": zip_bytes,
        "largest_file": largest.as_posix(),
        "largest_file_bytes": (root / largest).stat().st_size,
        "limits": {"max_file_mb": max_file_mb, "max_total_mb": max_total_mb},
    }
