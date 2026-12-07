"""Check every inline script without needing npm packages or a running server."""
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

root = Path(__file__).resolve().parents[1]
html = (root / 'templates/index.html').read_text(encoding='utf-8')
blocks = re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html, re.S)
with tempfile.TemporaryDirectory() as directory:
    for index, source in enumerate(blocks):
        path = Path(directory) / f'inline-{index}.js'
        path.write_text(source, encoding='utf-8')
        subprocess.run(['node', '--check', str(path)], check=True)
functions = re.findall(r'^    (?:async )?function (\w+)\(', '\n'.join(blocks), re.M)
duplicates = [name for name, count in Counter(functions).items() if count > 1]
assert not duplicates, f'Duplicate application functions: {duplicates}'
assert html.count('src="/static/vendor/tailwind.js"') == 1
assert html.count('href="/static/vendor/tailwind.css"') == 1
print(f'{len(blocks)} scripts syntax-valid; {len(functions)} unique app functions; local CSS/JS links OK')
