"""
Download tg-blog and Vue for self-hosting, without the Google Fonts import in tg-blog's stylesheet.

Usage: python tools/vendor_frontend.py <output directory>
"""
import re
import sys
from pathlib import Path

import requests

TG_BLOG = "1.3.15"
VUE = "3.5.48"

FILES = {
    "vue.js": f"https://cdn.jsdelivr.net/npm/vue@{VUE}/dist/vue.global.prod.js",
    "tg-blog.js": f"https://cdn.jsdelivr.net/npm/tg-blog@{TG_BLOG}/dist/tg-blog.umd.js",
    "tg-blog.css": f"https://cdn.jsdelivr.net/npm/tg-blog@{TG_BLOG}/dist/style.css",
}


def remove_google_fonts(css: str) -> str:
    css = re.sub(r'@import\s*(?:url\()?["\']https://fonts\.googleapis\.com[^"\']*["\']\)?;', '', css)
    # "Monospaced" is not a font family that browsers know
    css = css.replace("Inconsolata,Monospaced", "ui-monospace,monospace")
    if "fonts.googleapis.com" in css:
        raise ValueError("The stylesheet still loads Google Fonts, its import must have changed")
    return css


if __name__ == '__main__':
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for name, url in FILES.items():
        r = requests.get(url, timeout=60)
        r.raise_for_status()
        r.encoding = "utf-8"
        text = remove_google_fonts(r.text) if name.endswith(".css") else r.text
        (out / name).write_text(text, encoding="utf-8")
        print(f"Saved {out / name}")
