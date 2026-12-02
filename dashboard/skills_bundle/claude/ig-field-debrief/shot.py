"""Screenshot each .page of a Field Debrief HTML to PNGs (2x scale, for chat preview / DM).

Usage:
    python shot.py <work_dir> [html_name]

Writes page_1.png ... page_N.png into <work_dir>.
"""
import sys
import pathlib

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    raise SystemExit(
        "shot.py: Playwright is not installed. Run: pip install playwright "
        "(no browser download needed: this script uses your installed Chrome or Edge).")


def launch_browser(p):
    """Use the machine's own Chrome or Edge first (no download), then fall back
    to Playwright's bundled Chromium if the user has installed it."""
    last = None
    for kw in ({"channel": "chrome"}, {"channel": "msedge"}, {}):
        try:
            return p.chromium.launch(**kw)
        except Exception as e:  # not installed: try the next one
            last = e
    raise SystemExit(
        "shot.py: no browser found. Install Google Chrome or Microsoft Edge, "
        "or run: python -m playwright install chromium\n(" + str(last).splitlines()[0] + ")")


work = pathlib.Path(sys.argv[1]).resolve()
html_name = sys.argv[2] if len(sys.argv) > 2 else "debrief.html"
src = (work / html_name).as_uri()

with sync_playwright() as p:
    b = launch_browser(p)
    pg = b.new_page(viewport={"width": 794, "height": 1123}, device_scale_factor=2)
    pg.goto(src, wait_until="networkidle")
    pg.wait_for_timeout(1500)
    pages = pg.query_selector_all(".page")
    print("page count:", len(pages))
    for i, el in enumerate(pages, start=1):
        el.screenshot(path=str(work / f"page_{i}.png"))
        print("wrote page_%d.png" % i)
    b.close()
print("done")
