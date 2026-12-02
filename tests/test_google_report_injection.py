"""Injection guard tests for skills/blog-google/scripts/google_report.py.

Locks in the Rephlex fix of 2026-12-01. Report text comes from Google APIs and
carries third-party strings: a Search Console query is whatever someone typed into
Google. Before the fix, a query was pasted into the report HTML unescaped and
WeasyPrint rendered it, so a planted query made the PDF render fetch URLs (SSRF)
and attach a local file to the PDF. Measured on the unfixed code: two requests to
a local listener and an /EmbeddedFile in the PDF.

The fix has two layers, and both are tested: every Google-sourced string is
HTML-escaped, and the renderer's url_fetcher loads only the report's own charts.
"""
from __future__ import annotations

import http.server
import importlib.util
import sys
import threading
from pathlib import Path

import pytest

_image_file = pytest.importorskip("PIL.ImageFile")
_load_truncated = _image_file.LOAD_TRUNCATED_IMAGES
pytest.importorskip("weasyprint")
# Importing weasyprint sets PIL's process-wide ImageFile.LOAD_TRUNCATED_IMAGES to
# True, and this module is imported at collection, so every later test in the
# session would decode truncated images as valid (it broke the truncated-hero tests
# in test_hero_hardening.py and test_preflight_wave3.py). Put the flag back.
_image_file.LOAD_TRUNCATED_IMAGES = _load_truncated
pytest.importorskip("matplotlib")

ROOT = Path(__file__).resolve().parent.parent
REPORT_PATH = ROOT / "skills" / "blog-google" / "scripts" / "google_report.py"


@pytest.fixture(scope="module")
def report_module():
    spec = importlib.util.spec_from_file_location("google_report", REPORT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["google_report"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def listener():
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], hits
    srv.shutdown()


def _planted_query(port: int, secret: Path) -> str:
    return (
        f'seo tools<img src="http://127.0.0.1:{port}/img">'
        f'<link rel="attachment" href="{secret.resolve().as_uri()}">'
        f"<style>@import url(http://127.0.0.1:{port}/css);</style>"
    )


def test_planted_query_cannot_fetch_or_attach(report_module, listener, tmp_path):
    port, hits = listener
    secret = tmp_path / "secret.txt"
    secret.write_text("PLANTED-LOCAL-SECRET")
    data = {"gsc": {
        "totals": {"clicks": 5, "impressions": 100, "ctr": 5},
        "row_count": 1,
        "property": "sc-domain:example.com",
        "date_range": {"start": "2026-11-01", "end": "2026-11-28"},
        "rows": [{"query": _planted_query(port, secret), "clicks": 5, "impressions": 100,
                  "ctr": 5, "position": 3.2}],
    }}
    out = tmp_path / "out"
    result = report_module.generate_report("gsc-performance", data, "example.com", str(out), "both")

    assert result["error"] is None
    assert hits == [], f"renderer made network requests: {hits}"
    pdf = next(Path(f) for f in result["files"] if f.endswith(".pdf"))
    assert b"/EmbeddedFile" not in pdf.read_bytes(), "a local file was attached to the PDF"
    html = next(Path(f) for f in result["files"] if f.endswith(".html")).read_text()
    assert "<img src=\"http://127.0.0.1" not in html
    assert "&lt;img src=" in html


def test_fetcher_allows_only_chart_files(report_module, tmp_path):
    charts = tmp_path / "charts"
    charts.mkdir()
    chart = charts / "c.png"
    chart.write_bytes(b"\x89PNG\r\n\x1a\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    fetch = report_module._charts_only_fetcher(charts)

    assert fetch(chart.resolve().as_uri())  # inside charts_dir: loads
    for url in (outside.resolve().as_uri(), "file:///etc/hosts", "http://127.0.0.1:9/x",
                "https://example.com/a.css", f"file://{charts}/../outside.txt"):
        with pytest.raises(ValueError):
            fetch(url)
