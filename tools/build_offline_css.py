"""Regenerate the committed offline CSS using the vendored Tailwind compiler.

No npm or internet required. Run with Python and a local Chromium/Chrome binary:
    python tools/build_offline_css.py --browser /path/to/chrome
Runtime/end-user machines need neither this tool nor Chrome; CSS is bundled.
"""
import argparse
import html
import re
import subprocess
import tempfile
from pathlib import Path


def build(browser):
    root = Path(__file__).resolve().parents[1]
    template = (root / "templates/index.html").read_text(encoding="utf-8")
    # Scan source, not only visible DOM: include classes in dynamically rendered
    # invoice/ledger/modals and conditional branches as well as static markup.
    tokens = set(re.split(r'''[\s\"'`<>{}();=$]+''', template))
    classes = " ".join(sorted(t for t in tokens if t and len(t) < 160))
    vendor = (root / "static/vendor/tailwind.js").as_uri()
    source = ('<!doctype html><html><head><script src="' + vendor + '"></script>'
              '<script>tailwind.config={theme:{extend:{fontFamily:{sans:["Segoe UI","system-ui","-apple-system","Roboto","Helvetica Neue","Arial","sans-serif"]}}}};</script>'
              '</head><body><div class="' + html.escape(classes, quote=True) + '"></div></body></html>')
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder) / "compile.html"
        page.write_text(source, encoding="utf-8")
        result = subprocess.run([browser, "--headless", "--no-sandbox", "--disable-gpu",
                                 "--allow-file-access-from-files", "--dump-dom", "--virtual-time-budget=3000", page.as_uri()],
                                capture_output=True, text=True, timeout=45, check=True)
    styles = re.findall(r"<style[^>]*>(.*?)</style>", result.stdout, re.S)
    css = "\n".join(html.unescape(s) for s in styles if "tailwindcss" in s or "--tw-" in s)
    if len(css) < 10000 or ".w-4" not in css or ".flex" not in css:
        raise RuntimeError("Vendored compiler did not emit expected utility CSS")
    output = root / "static/vendor/tailwind.css"
    output.write_text("/* Precompiled offline utilities; regenerate with tools/build_offline_css.py. */\n" + css, encoding="utf-8")
    print(f"Wrote {output.name}: {output.stat().st_size} bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", required=True)
    build(parser.parse_args().browser)
