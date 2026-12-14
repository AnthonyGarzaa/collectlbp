"""Builds sitemap.xml, the list of pages search engines should index.

Run it from anywhere after adding, removing or renaming a page:

    python scripts/build_sitemap.py

Every *.html file in the site root is listed, except:
  - pages that carry <meta name="robots" content="noindex"> (the 404 page
    and the old redirect stubs), and
  - the pages in UNLINKED below, which nothing on the site links to any more.

The site address comes from the CNAME file, and each page's "last modified"
date from the file's own modification time.
"""
import datetime
import re
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "sitemap.xml"

# Old pages that are still on disk but no longer linked from anywhere.
UNLINKED = {"goods.html", "kit.html", "merch-ptr2.html"}

NOINDEX = re.compile(r'<meta\s+name="robots"\s+content="[^"]*noindex', re.I)


def main():
    domain = (ROOT / "CNAME").read_text(encoding="utf-8").strip()
    base = "https://" + domain + "/"
    entries = []
    for path in sorted(ROOT.glob("*.html")):
        if path.name in UNLINKED:
            continue
        if NOINDEX.search(path.read_text(encoding="utf-8")):
            continue
        # The home page is listed as the bare domain, and goes first.
        url = base if path.name == "index.html" else base + path.name
        day = datetime.date.fromtimestamp(path.stat().st_mtime).isoformat()
        entries.append((path.name != "index.html", url, day))
    entries.sort()
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for _, url, day in entries:
        lines.append("  <url><loc>%s</loc><lastmod>%s</lastmod></url>" % (escape(url), day))
    lines.append("</urlset>")
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print("listed %d pages -> %s" % (len(entries), OUT.name))


if __name__ == "__main__":
    main()
