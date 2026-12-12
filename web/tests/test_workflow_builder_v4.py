"""Static wiring checks for the v4 builder page (DOM behavior is exercised
against the mock by hand; see the plan's manual step). The page is one
self-contained document served under a nonce-only CSP."""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parent.parent / "static"
       / "workflow-builder.html").read_text(encoding="utf-8")


def _inline_scripts():
    return re.findall(r'<script nonce="__CSP_NONCE__">(.*?)</script>', SRC, re.S)


def test_page_links_style_css_and_uses_nonce_only_scripts():
    assert '<link rel="stylesheet" href="/static/style.css" />' in SRC or \
           '<link rel="stylesheet" href="/static/style.css">' in SRC
    assert '<script nonce="__CSP_NONCE__">' in SRC
    assert '<script src=' not in SRC


def test_inline_scripts_parse_under_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    body = _inline_scripts()
    assert body, "no nonce-tagged inline script found"
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write("\n".join(body))
        path = f.name
    r = subprocess.run([node, "--check", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_titlebar_shell():
    for needle in (
        'class="wc"', 'data-w="close"', 'data-w="max"', 'data-w="min"',
        'id="wfname"', 'id="tb-status"', 'id="btn-schedule"', 'id="btn-cancel"',
        'winClose', 'winMaximizeToggle', 'winMinimize',
        'winDragStart', 'winDragMove', 'winDragEnd',
        'gator-theme-effective', 'colorScheme',
    ):
        assert needle in SRC, needle


def test_no_banned_patterns():
    for banned in ('<select', '-webkit-app-region', 'window.prompt',
                   'motlab', 'wf-port', 'startConnect', '🐊', '🧠', '⏰'):
        assert banned not in SRC, banned


def test_canvas_engine_wiring():
    for needle in (
        'function render()', 'function chain()', 'function emitGraph()',
        'function hydrate(', 'function commit(', 'function undo(',
        'arrowclosed', 'markerWidth="12.5"', 'auto-start-reverse',
        'deletable', 'nodesConnectable', 'snap', 'Move here',
        'Add your first step', 'When should this run?', 'Report in Gator chat',
        'rf-minimap', 'rf-controls', 'ntb',
    ):
        assert needle in SRC, needle


def test_chain_derived_edges_no_free_connect():
    js = "\n".join(_inline_scripts())
    for banned in ('onConnectMove', 'startConnect', 'wf-temp', 'drag left dot'):
        assert banned not in js, banned
