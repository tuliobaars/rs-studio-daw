"""Tests verifying offline web frontend structure, zero CDN links, JS syntax, and fixture hygiene."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess

import pytest

EXTERNAL_URL_RE = re.compile(r"https?://(?!127\.0\.0\.1|localhost)", re.IGNORECASE)


def test_web_directory_structure_matches_spec(project_root: Path) -> None:
    web = project_root / "web"
    expected_files = [
        web / "index.html",
        web / "app" / "tokens.css",
        web / "app" / "app.css",
        web / "app" / "store.js",
        web / "app" / "loader.js",
        web / "app" / "transport.js",
        web / "app" / "main.js",
        web / "home" / "home.css",
        web / "home" / "home.js",
        web / "highway" / "highway.css",
        web / "highway" / "synth.js",
        web / "highway" / "highway.js",
    ]
    for fpath in expected_files:
        assert fpath.is_file(), f"Missing expected frontend file: {fpath}"
        assert fpath.stat().st_size > 200


def test_index_html_references_all_local_assets_only(project_root: Path) -> None:
    html = (project_root / "web" / "index.html").read_text(encoding="utf-8")
    assert EXTERNAL_URL_RE.search(html) is None

    refs = re.findall(r'(?:src|href)="([^"]+)"', html)
    assert len(refs) >= 10
    for ref in refs:
        assert not ref.startswith("http://")
        assert not ref.startswith("https://")
        assert not ref.startswith("//")
        assert (project_root / "web" / ref).is_file(), f"Broken local asset ref: {ref}"


def test_zero_external_urls_across_web_and_python(project_root: Path) -> None:
    offenders: list[str] = []
    for folder in ("web", "rs_daw"):
        for path in (project_root / folder).rglob("*"):
            if not path.is_file() or path.suffix not in (".html", ".css", ".js", ".py"):
                continue
            text = path.read_text(encoding="utf-8")
            if EXTERNAL_URL_RE.search(text):
                offenders.append(str(path.relative_to(project_root)))
    assert offenders == [], f"External URLs found in offline project: {offenders}"


def test_javascript_files_parse_cleanly_if_node_available(project_root: Path) -> None:
    node = shutil.which("node")
    js_files = sorted((project_root / "web").rglob("*.js"))
    assert len(js_files) >= 6

    for js_file in js_files:
        content = js_file.read_text(encoding="utf-8")
        assert '"use strict";' in content
        if node:
            res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True)
            assert res.returncode == 0, f"JS syntax error in {js_file}: {res.stderr}"


def test_javascript_store_and_loader_runtime_if_node_available(project_root: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available for JS runtime smoke test")

    script = (
        f"require({str(project_root / 'web' / 'app' / 'store.js')!r});\n"
        f"require({str(project_root / 'web' / 'app' / 'loader.js')!r});\n"
        f"require({str(project_root / 'web' / 'app' / 'transport.js')!r});\n"
        f"require({str(project_root / 'web' / 'highway' / 'highway.js')!r});\n"
        "const store = new globalThis.RSDaw.StudioStore();\n"
        "const demo = globalThis.RSDaw.buildEmbeddedDemoChart();\n"
        "store.setState({ activeChart: demo, route: 'highway' });\n"
        "if (store.getActiveArrangement().notes.length < 20) process.exit(2);\n"
        "if (globalThis.RSDaw.formatTime(65.4) !== '1:05.4') process.exit(3);\n"
        "const transport = new globalThis.RSDaw.TransportController(store);\n"
        "transport.seek(2.5);\n"
        "if (Math.abs(store.getState().currentTime - 2.5) > 1e-6) process.exit(4);\n"
    )
    res = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, f"JS runtime smoke test failed: {res.stderr}"


def test_no_copyrighted_media_or_forbidden_hygiene_artifacts(project_root: Path) -> None:
    forbidden_exts = {".mp3", ".m4a", ".psarc", ".rdata", ".rhistory", ".rproj"}
    forbidden_names = {".git", ".rproj.user", "agents.md", "claude.md", ".agents", "songs"}

    for item in project_root.rglob("*"):
        name_lower = item.name.lower()
        assert name_lower not in forbidden_names, f"Forbidden hygiene artifact present: {item}"
        if item.is_file():
            assert item.suffix.lower() not in forbidden_exts, f"Forbidden file extension: {item}"
