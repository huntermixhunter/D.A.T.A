"""The chat renderer must not let a model's reply add HTML attributes, and
nothing in a reply may launch a program without a click (Worf, 2026-11-30).

Runs the real renderMarkdown from app.js under Node, so no browser is needed.

    python -m pytest tests/test_markdown_safety.py -q
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "app.js"
NODE = shutil.which("node")


def _renderer_source() -> str:
    src = APP_JS.read_text(encoding="utf-8", errors="replace")
    start = src.index("const _PATH_RE")
    fn = src.index("function renderMarkdown(raw) {", start)
    end = src.index("\n}\n", fn) + 3
    return src[start:end].replace("\r\n", "\n")


def render(*texts) -> list:
    # The renderer uses NUL bytes as placeholder markers, so the script goes
    # through a file and the inputs through stdin, never the command line.
    import tempfile
    # Minimal browser stand-ins for code that sits between the helpers and
    # the renderer (retail watches the page for local images).
    stubs = ("globalThis.MutationObserver = class { observe() {} disconnect() {} };\n"
             "globalThis.document = { body: { nodeType: 1, matches: () => false,"
             " querySelectorAll: () => [] } };\n")
    script = (stubs + "const API_BASE = 'http://localhost:7777';\n" + _renderer_source() +
              "\nconst inputs = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
              "process.stdout.write(JSON.stringify(inputs.map(renderMarkdown)));\n")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "render.js"
        path.write_text(script, encoding="utf-8")
        out = subprocess.run([NODE, str(path)], input=json.dumps(list(texts)), capture_output=True,
                             text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def attributes(html: str) -> list:
    """Every (tag, attribute name) a browser would see."""
    from html.parser import HTMLParser
    seen = []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            seen.extend((tag, name) for name, _ in attrs)

    P().feed(html)
    return seen


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_quote_in_an_address_cannot_add_an_attribute():
    img, link, local, bare = render(
        '![a](https://x.invalid/"onerror="alert`1`)',
        "[x](https://a.example/\"onmouseover=\"alert(1))",
        "![b](C:\\pics\\x\"onerror=\"alert(1).png)",
        "go to https://a.example/x'onfocus='alert(1)' now",
    )
    for html in (img, link, local, bare):
        names = {name for _, name in attributes(html)}
        assert not {n for n in names if n.startswith("on")}, html
    assert "&quot;onerror=&quot;" in img


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_ordinary_links_images_and_paths_still_render():
    link, img, path = render(
        "See [the docs](https://openrouter.ai/docs?a=1&b=2) now",
        "![chart](https://example.com/c.png)",
        "Saved to `C:\\Users\\x\\notes.md`",
    )
    assert 'href="https://openrouter.ai/docs?a=1&amp;b=2"' in link
    assert '<img class="md-img" src="https://example.com/c.png"' in img
    assert 'data-open-path="C:\\Users\\x\\notes.md"' in path


def test_open_is_only_ever_posted():
    src = APP_JS.read_text(encoding="utf-8", errors="replace")
    assert "/open?path=" not in src
    i = src.index("function openPath(path)")
    assert "method: 'POST'" in src[i:i + 600]
