"""Writes the link-preview tags into every page's <head>.

These are the Open Graph tags (and the one Twitter/X tag) that Discord, X,
Facebook, iMessage, Slack, WhatsApp and the like read to draw a preview card
when someone shares a page: a title, a description and a picture.

Run it from anywhere after adding a page, or after changing a page's title,
description or leading pictures:

    python scripts/build_link_previews.py           # rewrite the tags
    python scripts/build_link_previews.py --list    # only show each page's picture

For each page the title comes from <title>, the description from
<meta name="description"> and the address from <link rel="canonical">. The
picture is one already used on the page: the first one in the page's content
that suits a preview card (see pick_image). No copies are made; the tag points
at the original file. Pages with no suitable picture use the site's icon, as
do the pages in ICON_PAGES. To choose a page's picture by hand, add it to
IMAGE below.

Skipped: the old redirect stubs (pages that only forward to another page).
The tags are rewritten in place each run, so running it twice changes nothing.
"""
import html
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, unquote

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SITE_NAME = "PaRappa Corner"

# The picture used when a page has none that suits: (file, description).
DEFAULT = ("par.png", "PaRappa Corner")
# Pages that load vib.css. Not the Vibri icon: it is white line art on a clear
# background, which disappears on the white cards most apps draw.
VIB_DEFAULT = ("vib/art/JPcover.png", "Vib-Ribbon Japanese cover art")

# Pictures chosen by hand, page -> file (as written in the page's src).
IMAGE = {
    "chars-ujl.html": "Parappa Site/Characters/thelammy.png",    # Lammy leads her own cast
}

# Pages that keep the site's icon whatever pictures they hold: the home page
# (the icon is the site's face), and pages whose only pictures are other
# companies' logos or decoration.
ICON_PAGES = {"index.html", "donate.html", "search.html"}

# Pictures that are part of the page furniture, not its subject: header and
# menu art, the RodneyFun "goodies" banner, the Lammy pages' decorative renders.
# Previews/ holds the small WebP stand-ins made by build_previews.py; share
# pictures use the originals (JPEG and PNG are understood by every app).
SKIP = re.compile(
    r"(^|/)(goodies|par|title)\.png$|/nav/|(^|/)LammyStuff/[^/]+$|(^|/)LammyStuff/Renders/|^Previews/", re.I)

FORMATS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
MAX_BYTES = 5 * 1024 * 1024      # X refuses pictures over 5 MB
SMALL_BYTES = 1024 * 1024        # preferred: loads fast, and WhatsApp skips heavy ones
LOOK_AT = 12                     # only the first pictures of a page represent it

IMG = re.compile(r"<img\b[^>]*>", re.I)
ATTR = r'\b%s="([^"]*)"'
OLD_TAGS = re.compile(r'[ \t]*<meta (?:property="og:|name="twitter:)[^>]*>\r?\n')


def site_files():
    """Every file that is, or can be, published: tracked or not ignored."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    return set(out.split("\0"))


def attr(tag, name):
    m = re.search(ATTR % name, tag)
    return m.group(1) if m else ""


def content_of(page):
    """The page's own content, without the shared header, menus and footer."""
    for start, end in (('class="page active"', '<div class="footer"'), ("<main", "</main>")):
        a = page.find(start)
        if a >= 0:
            b = page.find(end, a)
            return page[a:b if b >= 0 else len(page)]
    return ""


def candidates(page, files):
    """The first pictures in the page's content that could be a preview:
    (file, width, height, bytes, alt text)."""
    seen, out = set(), []
    for tag in IMG.findall(content_of(page)):
        alt = html.unescape(attr(tag, "alt"))
        # a small preview's full-size original first, then the picture itself
        for src in (attr(tag, "data-full"), attr(tag, "src")):
            path = unquote(src.split("#")[0].split("?")[0])
            if not path or path in seen or "://" in path or path.startswith("data:"):
                continue
            seen.add(path)
            if not path.lower().endswith(FORMATS) or SKIP.search(path) or path not in files:
                continue
            size = (ROOT / path).stat().st_size
            if size > MAX_BYTES:
                continue
            try:
                with Image.open(ROOT / path) as im:
                    w, h = im.size
            except Exception:
                continue
            if w < 200 or h < 200:
                continue             # too small for any card (Facebook's minimum)
            out.append((path, w, h, size, alt))
        if len(out) >= LOOK_AT:
            break
    return out


def pick_image(page, files):
    """A preview card shows a picture about 1200 x 630 at most, cropped toward
    that shape. So: big enough to be sharp, not a banner or a tall strip, and
    as light a file as the page offers. The earliest picture wins in each tier."""
    found = candidates(page, files)

    def shape_ok(w, h):
        return 0.55 <= w / h <= 2.4

    tiers = (
        lambda w, h, size: w >= 500 and h >= 300 and shape_ok(w, h) and size <= SMALL_BYTES,
        lambda w, h, size: w >= 500 and h >= 300 and shape_ok(w, h),
        lambda w, h, size: w >= 300 and shape_ok(w, h),
        lambda w, h, size: shape_ok(w, h),      # small (200px and up): shown as a thumbnail
    )
    for fits in tiers:
        for path, w, h, size, alt in found:
            if fits(w, h, size):
                return path, w, h, alt
    return None


def image_for(name, page, files):
    if name in IMAGE:
        path = unquote(IMAGE[name])
        alt = ""
        for tag in IMG.findall(page):
            if unquote(attr(tag, "src")) == path or unquote(attr(tag, "data-full")) == path:
                alt = html.unescape(attr(tag, "alt"))
                break
        with Image.open(ROOT / path) as im:
            return (path, im.size[0], im.size[1], alt), "by hand"
    picked = None if name in ICON_PAGES else pick_image(page, files)
    if picked:
        return picked, "from page"
    path, alt = VIB_DEFAULT if "vib.css" in page else DEFAULT
    with Image.open(ROOT / path) as im:
        return (path, im.size[0], im.size[1], alt), "site icon"


def meta(page, pattern):
    m = re.search(pattern, page, re.I | re.S)
    return m.group(1).strip() if m else ""


def build_tags(name, page, files):
    title = meta(page, r"<title>(.*?)</title>")
    desc = meta(page, r'<meta name="description" content="([^"]*)"')
    url = meta(page, r'<link rel="canonical" href="([^"]*)"')
    (path, w, h, alt), how = image_for(name, page, files)
    domain = (ROOT / "CNAME").read_text(encoding="utf-8").strip()
    image_url = "https://%s/%s" % (domain, quote(path, safe="/"))
    alt = re.sub(r"\s+", " ", alt).strip() or SITE_NAME
    if len(alt) > 200:
        alt = alt[:197].rstrip() + "..."
    # A wide, sharp picture gets the large card; anything else the small square one.
    card = "summary_large_image" if w >= 600 and w / h >= 1.2 else "summary"

    tags = [
        ("property", "og:site_name", SITE_NAME),
        ("property", "og:type", "website"),
        ("property", "og:locale", "en_US"),
        ("property", "og:title", title),
        ("property", "og:description", desc),
        ("property", "og:url", url),
        ("property", "og:image", image_url),
        ("property", "og:image:width", str(w)),
        ("property", "og:image:height", str(h)),
        ("property", "og:image:alt", html.escape(alt, quote=True)),
        ("name", "twitter:card", card),
    ]
    # title and description are copied as written in the page, already escaped
    return [(k, n, v) for k, n, v in tags if v], (path, w, h, how, card)


def write_tags(page, tags):
    """Replace the page's preview tags with a fresh block after the canonical
    link (or the description, or the title), keeping that line's indent."""
    page = OLD_TAGS.sub("", page)
    for anchor in (r'[ \t]*<link rel="canonical"[^>]*>\r?\n',
                   r'[ \t]*<meta name="description"[^>]*>\r?\n',
                   r"[ \t]*<title>.*?</title>\r?\n"):
        m = re.search(anchor, page, re.I | re.S)
        if m:
            break
    else:
        raise ValueError("no <title> to anchor the tags to")
    line = m.group(0)
    indent = re.match(r"[ \t]*", line).group(0)
    nl = "\r\n" if line.endswith("\r\n") else "\n"
    block = "".join('%s<meta %s="%s" content="%s">%s' % (indent, k, n, v, nl) for k, n, v in tags)
    return page[:m.end()] + block + page[m.end():]


def main():
    only_list = "--list" in sys.argv[1:]
    files = site_files()
    changed = 0
    for path in sorted(ROOT.glob("*.html")):
        page = path.read_text(encoding="utf-8")
        head = page[:page.find("</head>")]
        if 'http-equiv="refresh"' in head:
            continue                                   # a redirect stub
        tags, (image, w, h, how, card) = build_tags(path.name, page, files)
        print("%-34s %-9s %-19s %4dx%-4d %s" % (path.name, how, card, w, h, image))
        if only_list:
            continue
        new = write_tags(page, tags)
        if new != page:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(new)
            changed += 1
    if not only_list:
        print("%d pages updated" % changed)


if __name__ == "__main__":
    main()
