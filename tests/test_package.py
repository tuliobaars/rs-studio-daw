"""Tests for the upload packager (rs_daw.package / ``python3 -m rs_daw package``) and the repo's size limits."""

from __future__ import annotations

import json
from pathlib import Path
import zipfile

import pytest

from rs_daw.cli import main
from rs_daw.package import PackageError, build_package, collect_files


ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict, Path]:
    out = tmp_path_factory.mktemp("pkg") / "upload.zip"
    return build_package(ROOT, out), out


def test_project_fits_the_upload_limits(built: tuple[dict, Path]) -> None:
    report, out = built
    assert report["zip_bytes"] == out.stat().st_size <= 50 * 1024 * 1024
    assert report["largest_file_bytes"] <= 10 * 1024 * 1024
    with zipfile.ZipFile(out) as zf:
        assert all(info.file_size <= 10 * 1024 * 1024 for info in zf.infolist())
        assert zf.testzip() is None


def test_archive_is_clean_and_complete(built: tuple[dict, Path], project_root: Path) -> None:
    report, out = built
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
    assert report["files"] == len(names)
    folder = report["folder"]
    assert all(n.startswith(folder + "/") for n in names)
    rel = {n[len(folder) + 1 :] for n in names}
    for required in ("README.md", "pyproject.toml", "rs_daw/mp3.py", "rs_daw/package.py", "web/index.html", "web/jam/jam.js",
                     "web/app/webmidi.js", "web/presets/library.js", "tests/test_package.py"):  # fmt: skip
        assert required in rel, required
    banned = ("__pycache__", ".pytest_cache", ".ruff_cache", "studio_data/", "dist/", ".git/", ".pyc")
    assert not [n for n in rel if any(b in n for b in banned)]


def test_archive_is_reproducible(project_root: Path, tmp_path: Path, built: tuple[dict, Path]) -> None:
    _, first = built
    second = tmp_path / "again.zip"
    build_package(project_root, second)
    assert second.read_bytes() == first.read_bytes()


def _toy_project(tmp_path: Path) -> Path:
    root = tmp_path / "toy"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("x = 1\n")
    (root / "pkg" / "__pycache__").mkdir()
    (root / "pkg" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"\0")
    (root / "studio_data" / "sessions").mkdir(parents=True)
    (root / "studio_data" / "sessions" / "ses_0001.json").write_text("{}")
    (root / "README.md").write_text("toy\n")
    return root


def test_limits_and_hygiene_are_enforced(tmp_path: Path) -> None:
    root = _toy_project(tmp_path)
    assert [p.as_posix() for p in collect_files(root)] == ["README.md", "pkg/mod.py"]
    (root / "big.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    out = tmp_path / "toy.zip"
    with pytest.raises(PackageError, match="big.bin is 2.0 MB"):
        build_package(root, out, max_file_mb=1)
    assert not out.exists()
    (root / "big.bin").write_bytes(bytes(range(256)) * 4096 * 3)  # ~3 MB, compresses poorly-ish
    with pytest.raises(PackageError, match="Archive would be"):
        build_package(root, out, max_total_mb=0.001)
    assert not out.exists() and not list(tmp_path.glob("*.tmp"))
    (root / "big.bin").unlink()
    (root / "song.mp3").write_bytes(b"ID3")
    with pytest.raises(PackageError, match="forbidden file type .mp3"):
        build_package(root, out)
    (root / "song.mp3").unlink()
    (root / "AGENTS.md").write_text("no")
    with pytest.raises(PackageError, match="forbidden artifact"):
        build_package(root, out)


def test_package_cli_reports_json_and_fails_with_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _toy_project(tmp_path)
    assert main(["package", "--root", str(root), "-o", str(tmp_path / "ok.zip")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok" and report["files"] == 2 and report["folder"] == "toy"
    (root / "huge.bin").write_bytes(b"\0" * (1024 * 1024 + 1))
    assert main(["package", "--root", str(root), "--max-file-mb", "1", "-o", str(tmp_path / "no.zip")]) == 2
    captured = capsys.readouterr()
    assert "huge.bin" in (captured.err + captured.out)
